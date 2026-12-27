"""A playlist that could not be READ BACK is not a playlist that stored nothing.

REPORTED (unified log, after a Navidrome rescan)
------------------------------------------------
    Playlist verification failed; retaining last verified reverse membership
    (playlist=Alternative Rock - Top Tracks status=FAILED)
    ⚠️ Playlist FAILED 'Alternative Rock - Top Tracks':
        requested=300 stored=0 missing=300

...for every playlist in the run, including 300-track genre playlists that
had been building successfully for months. Alongside it:

    Navidrome getPlaylist failed after 1 attempts ... ReadTimeout

⚠️ THE CAUSE. ``read_stored_membership`` returns ``None`` when the server cannot
be reached. ``verify_membership`` collapsed that into FAILED with
``stored_count=0`` — so a read TIMEOUT was reported as total data loss, and
``record_verified_membership`` refused to write the reverse membership for any
of them.

A WRITE failure is genuinely FAILED: there the ids really did not reach storage.
The two cases are now distinct.
"""

from __future__ import annotations

import pytest

from services.playlists.playlist_publish_service import (
    STATUS_UNVERIFIED,
    build_diagnostics,
    record_verified_membership,
    verify_membership,
)


class TestTheTwoCasesAreDistinct:
    def test_an_unreadable_playlist_is_unverified_not_failed(self):
        result = verify_membership(["a", "b", "c"], None)
        assert result["status"] == STATUS_UNVERIFIED
        assert result["readback"] is False

    def test_it_does_not_claim_every_track_is_missing(self):
        """⭐ The reported message. We do not know, so we must not say."""
        result = verify_membership(["a", "b", "c"], None)
        assert result["missing_ids"] == []
        assert result["stored_ids"] == []
        assert result["requested_count"] == 3

    def test_a_write_failure_is_still_failed(self):
        result = verify_membership(["a", "b"], [], publish_failed=True)
        assert result["status"] == "FAILED"
        assert result["missing_ids"] == ["a", "b"]

    def test_a_genuinely_empty_playlist_is_partial_not_success(self):
        """Read back successfully and got nothing.

        ⚠️ PRE-EXISTING BEHAVIOUR, pinned here rather than changed: every
        requested id is reported missing, so the playlist is visibly not
        correct. (It reports PARTIAL, not FAILED — ``membership_status``
        reserves FAILED for an exact mismatch it can prove; an empty read is
        reported as unresolved so the ids get a second resolution attempt.)
        """
        result = verify_membership(["a", "b"], [])
        assert result["status"] == "PARTIAL"
        assert result["missing_ids"] == ["a", "b"]
        assert result["stored_ids"] == []

    def test_an_exact_match_is_still_success(self):
        assert verify_membership(["a"], ["a"])["status"] == "SUCCESS"

    def test_a_dropped_id_is_still_partial(self):
        result = verify_membership(["a", "b"], ["a"])
        assert result["status"] == "PARTIAL"
        assert result["missing_ids"] == ["b"]

    def test_unresolved_ids_are_still_carried_through(self):
        result = verify_membership(["a"], None, unresolved_ids=["x"])
        assert result["unresolved_ids"] == ["x"]


class TestReverseMembershipIsStillProtected:
    def test_unverified_does_not_record(self):
        """⚠️ 'Could not check' must never be upgraded to 'checked and fine'.

        The reverse membership backs ``playlists_included_in``; writing the
        requested ids when the real contents are unknown would corrupt it.
        """
        assert record_verified_membership("P", "pl", verify_membership(["a"], None)) is False

    def test_failed_does_not_record(self):
        assert (
            record_verified_membership(
                "P", "pl", verify_membership(["a"], [], publish_failed=True)
            )
            is False
        )

    @pytest.mark.parametrize("status_ids", [(["a"], ["a"])])
    def test_success_still_records(self, status_ids):
        requested, stored = status_ids
        assert (
            record_verified_membership(
                "P", "pl", verify_membership(requested, stored)
            )
            is True
        )


class TestTheDiagnosticsSayUnverified:
    def test_the_publish_status_is_unverified(self):
        result = build_diagnostics(
            "P",
            playlist_type="genre",
            input_hash="h",
            rows=[],
            selected=[],
            excluded=[],
            verification=verify_membership(["a"], None),
        )
        assert result["publish_status"] == STATUS_UNVERIFIED


class TestTheScanSummaryCountsItSeparately:
    _CFG = {
        "playlists": {
            "show_created": False,
            "show_updated": False,
            "show_failed": False,
            "show_skipped": False,
        }
    }

    def test_an_unread_write_is_not_counted_as_failed(self):
        """⭐ The real shape from the log: the write happened, the readback did not.

        ``created``/``updated`` still lead — the playlist WAS written — but the
        outcome must not be ``failed``, and the tally must record that it went
        unverified.
        """
        from helpers import scan_log

        scan_log.reset_playlist_outcomes()
        outcome = scan_log.playlist_outcome(
            "Some Playlist", {"updated": 1, "unverified": 1}, config=self._CFG
        )
        assert outcome == "updated"
        counts = scan_log.playlist_outcome_summary()
        assert counts["failed"] == 0, "an unread write is not a failure"
        assert counts["updated"] == 1

    def test_unverified_alone_is_its_own_outcome(self):
        """Nothing created/updated, only a readback that failed."""
        from helpers import scan_log

        scan_log.reset_playlist_outcomes()
        outcome = scan_log.playlist_outcome(
            "Some Playlist", {"unverified": 1}, config=self._CFG
        )
        assert outcome == "unverified"
        counts = scan_log.playlist_outcome_summary()
        assert counts["unverified"] == 1
        assert counts["failed"] == 0

    def test_the_summary_tally_has_the_key(self):
        from helpers import scan_log

        scan_log.reset_playlist_outcomes()
        counts = scan_log.playlist_outcome_summary()
        assert "unverified" in counts

    def test_a_real_failure_is_still_counted_as_failed(self):
        """The distinction must not hide genuine write failures."""
        from helpers import scan_log

        scan_log.reset_playlist_outcomes()
        outcome = scan_log.playlist_outcome(
            "Some Playlist", {"failed": 1}, config=self._CFG
        )
        assert outcome == "failed"
        assert scan_log.playlist_outcome_summary()["failed"] == 1


class TestALockRefusalIsRecordedAsFailed:
    def test_lock_refusal_returns_failure_and_counts_it(self, monkeypatch):
        """@locked returned None, so the body — and playlist_outcome — never ran."""
        from contextlib import contextmanager

        import services.catalogue_mutation_lock as lock
        from helpers import scan_log
        from services.popularity.stages import finalise_stage as fs

        @contextmanager
        def _refuse(reason, **kwargs):
            yield False

        monkeypatch.setattr(lock, "catalogue_mutation_lock", _refuse)
        scan_log.reset_playlist_outcomes()

        result = fs._sync_playlist_to_navidrome("Rock - Top Tracks", ["t1", "t2"])

        assert result["failed"] == 1
        assert result["publish_status"] == "FAILED"
        assert scan_log.playlist_outcome_summary()["failed"] == 1
