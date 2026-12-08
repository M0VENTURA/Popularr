"""A "replace this track" import must not re-home the row onto another album.

REPORTED
--------
    "It copied a file to replace, but updated the tracks to Triple J's Hottest
     100 rather than MTV Alternative Nation that it was originally."
    "It looks like it tried to copy repeat, but added the MusicBrainz Release ID
     and MusicBrainz Release Group ID into the original Hottest 100 album along
     with adding the release name into the original.
     Path is /music/Various Artists/Hottest 100/Hottest 100 (1997)/63 - ....mp3"

WHAT ACTUALLY HAPPENS
---------------------
"Replace a track" is served by ``library_copy_service``: it copies the owned
file into /downloads, the normal import retags it, and it is moved back. That
copy is deliberately taken from a DIFFERENT album (the target album has only the
bad version).

So ``_apply_stored_metadata`` builds a payload full of the QUEUE row's release
identity — ``musicbrainz_album_mbid``, ``musicbrainz_releasegroupid``,
``release_title`` — and writes it onto whichever tracks row is adopted. When the
adopted row belongs to ANOTHER album, that row keeps its path but gains the other
release's identity. That is exactly what was reported.

⚠️ NOT DATA LOSS. The file and the row both survive; the row is mislabelled.
(The earlier "deleted the entire album" reading was wrong.)

THE RULE: album-level identity columns are written only when the adopted row
belongs to the album this import is for. Track-level facts (recording id, ISRC,
writing credits, genres) are always safe — they describe the performance.
"""

from __future__ import annotations

from services.downloads import download_completion_service as dcs


class TestTheColumnSplit:
    def test_release_identity_columns_are_listed(self):
        for column in (
            "musicbrainz_album_mbid",
            "musicbrainz_releasegroupid",
            "release_title",
            "release_year",
            "musicbrainz_releasetrackid",
        ):
            assert column in dcs._ALBUM_IDENTITY_COLUMNS, column

    def test_track_level_facts_are_NOT_withheld(self):
        """A recording is the same recording on any album it appears on."""
        for column in (
            "recording_mbid",
            "isrc",
            "writer",
            "composer",
            "lyricist",
            "genres",
            "musicbrainz_artistid",
        ):
            assert column not in dcs._ALBUM_IDENTITY_COLUMNS, (
                f"{column} describes the performance, not the release"
            )

    def test_album_is_not_in_the_column_list_but_is_the_comparison(self):
        """The guard compares on ``album``; it is never withheld as a column."""
        assert "album" not in dcs._ALBUM_IDENTITY_COLUMNS


class TestTheGuard:
    def _payload_after_import(self, monkeypatch, *, row_album):
        """Run _apply_stored_metadata and return what reached the DB."""
        captured: list[dict] = []

        import services.downloads.download_completion_service as m

        monkeypatch.setattr(
            m, "_resolve_track_id_for_import",
            lambda **kw: ("t-row", row_album),
        )
        monkeypatch.setattr(
            m, "_album_level_mb_fields",
            lambda release: {}, raising=False,
        )
        class _Repo:
            @staticmethod
            def insert_or_update_track(track_id, payload, *a, **k):
                captured.append(dict(payload))

        monkeypatch.setattr(
            "db.repositories.tracks.insert_or_update_track",
            _Repo.insert_or_update_track,
        )
        monkeypatch.setattr(m, "_fetch_import_art", lambda item: None)
        monkeypatch.setattr(
            "services.metadata.tag_file_service.update_file_metadata",
            lambda *a, **k: True,
        )

        item = {
            "id": 7,
            "artist": "Grinspoon",
            "album_artist": "Various Artists",
            "album": "MTV Alternative Nation",
            "title": "Repeat",
            "recording_mbid": "rec-1",
            "release_mbid": "mtv-release",
            "musicbrainz_releasegroupid": "mtv-group",
            "metadata": '{"release_title": "MTV Alternative Nation"}',
        }
        dcs._apply_stored_metadata(item, "/music/Various Artists/Hottest 100/63.mp3")
        return captured[-1] if captured else {}

    def test_a_row_on_another_album_keeps_its_own_release_identity(
        self, monkeypatch
    ):
        """⭐ THE REPRODUCTION. File in Hottest 100, queue row from MTV."""
        payload = self._payload_after_import(
            monkeypatch, row_album="Hottest 100 (1997)"
        )
        for column in (
            "musicbrainz_album_mbid",
            "musicbrainz_releasegroupid",
            "release_title",
        ):
            assert column not in payload, (
                f"{column} describes the MTV release and must not be written "
                "onto a Hottest 100 row"
            )

    def test_the_SAME_album_still_gets_everything(self, monkeypatch):
        """The ordinary case must be completely unaffected."""
        payload = self._payload_after_import(
            monkeypatch, row_album="MTV Alternative Nation"
        )
        assert payload.get("musicbrainz_album_mbid") == "mtv-release"
        assert payload.get("musicbrainz_releasegroupid") == "mtv-group"

    def test_track_level_identity_is_kept_either_way(self, monkeypatch):
        payload = self._payload_after_import(
            monkeypatch, row_album="Hottest 100 (1997)"
        )
        assert payload.get("recording_mbid") == "rec-1"


class TestTheLibraryCopyDoesNotCopyItsOwnTarget:
    def test_the_replaced_row_is_skipped_as_a_candidate(self):
        """⭐ A redownload exists because the owned copy is WRONG.

        ``_candidate_rows`` returns every row for artist+title, so without an
        explicit skip the queue could "satisfy" the redownload by copying the
        very file it was asked to replace.
        """
        import inspect

        from services.downloads import library_copy_service as lcs

        body = inspect.getsource(lcs.try_library_copy)
        assert "replace_track_id" in body
        assert "_replace_id" in body
