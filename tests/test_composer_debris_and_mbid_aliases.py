"""Composer corruption and MBID field aliases.

REPORTED

1. A track's composer had become
   ``"Dion Rambo, Jacques Richmond, D Rambo, J Richmond • ['Dion Rambo', 'Jacques Richmond'], ..."``
   — a human string, then a Python list repr, then an escaped copy — and the
   local-correction guard then PROTECTED that garbage from Navidrome's clean
   value ("winner='existing'").

2. ``recording_mbid`` held the RELEASE-TRACK id while ``musicbrainz_trackid``
   held a different value, because the file tag ``musicbrainz_trackid`` was
   accepted as an alias for the recording id.

CAUSE (1)

The composer credit had no normaliser of its own: a Python list reaching the tag
writer was written as ``str(list)`` into the TCOM frame, and the read-side
splitter split that repr on its own commas (``_CREDIT_SPLIT_RE`` does not know
about ``'``/``[``/``]``), so the debris was written back and re-split on the next
import — nesting a level deeper every scan.
"""

from __future__ import annotations

import pytest

from services.metadata.tag_file_service import _writer_names_text
from services.scanning import reconciliation as rec
from services.scanning.metadata_extractor import split_credit_names


CORRUPTED = (
    "Dion Rambo, Jacques Richmond, D Rambo, J Richmond "
    "• ['Dion Rambo', 'Jacques Richmond', 'D Rambo', 'J Richmond']"
)


class TestDebrisDetection:
    @pytest.mark.parametrize("value", [
        CORRUPTED,
        "['Dion Rambo', 'Jacques Richmond']",
        "\\'Dion Rambo\\'",
        'Names • ["A", "B"]',
    ])
    def test_serialised_debris_is_flagged(self, value):
        assert rec._looks_like_serialised_debris(value) is True

    @pytest.mark.parametrize("value", [
        "Dion Rambo, Jacques Richmond",
        "AC/DC",
        'Tyler "T-Bone" Spencer',   # balanced quotes are a real name
        "[Unknown]",                # balanced brackets are a real name
        "",
    ])
    def test_real_values_are_not_flagged(self, value):
        assert rec._looks_like_serialised_debris(value) is False


class TestAMalformedLocalValueIsNotProtected:
    def test_a_corrupted_composer_does_not_win_the_conflict(self):
        existing = {"composer": CORRUPTED, "metadata_dirty_for_navidrome": True}
        payload = {"composer": "Dion Rambo, Jacques Richmond"}
        conflicts = rec.local_authority_conflicts(existing, payload)
        assert "composer" not in conflicts, (
            "the corrupted value must not be protected as a local correction"
        )

    def test_a_genuine_local_correction_is_still_protected(self):
        """CONTROL: a real user edit must survive the import."""
        existing = {"composer": "Dion Rambo, Jacques Richmond"}
        payload = {"composer": "Someone Else"}
        assert "composer" in rec.local_authority_conflicts(existing, payload)


class TestComposerIsRepairedOnRead:
    @pytest.mark.parametrize("value", [
        CORRUPTED,
        "['Dion Rambo', 'Jacques Richmond']",
    ])
    def test_a_list_repr_splits_into_clean_names(self, value):
        names = split_credit_names(value)
        assert names[:2] == ["Dion Rambo", "Jacques Richmond"]
        assert not any("[" in n or "'" in n for n in names), names

    @pytest.mark.parametrize("value,expected", [
        # The reported shape: human names, then a COMMA-separated list repr.
        # Nothing here may survive as ``"['Katherine ..."``.
        (
            "Katherine K. Davis, Henry Onorati, Harry Simeone, "
            "['Katherine K. Davis', 'Henry Onorati', 'Harry Simeone', \"['Katherine \"]",
            ["Katherine K. Davis", "Henry Onorati", "Harry Simeone"],
        ),
        (
            "Felix Bernard, ['Felix Bernard', \"['Felix Bernard'\", '\"[']",
            ["Felix Bernard"],
        ),
        (
            "[traditional], ['[traditional]', \"['[traditional]'\"]",
            ["[traditional]"],
        ),
        (
            "['Bon Scott', 'Angus Young', 'Malcolm Young'], "
            "[\"['Bon Scott'\", \"'Angus Young'\", \"'Malcolm Young'\"]",
            ["Bon Scott", "Angus Young", "Malcolm Young"],
        ),
    ])
    def test_comma_embedded_and_nested_reprs_are_dropped(self, value, expected):
        names = split_credit_names(value)
        assert names == expected, names
        # ``[traditional]`` is a legitimate credit; list SYNTAX is not.
        assert not any("['" in n or "']" in n or "\\" in n for n in names), names


class TestTheImportPayloadIsClean:
    def test_the_reported_comma_debris_never_reaches_the_db(self):
        from services.scanning.metadata_extractor import extract_track_metadata

        extracted = extract_track_metadata({
            "id": "song-1",
            "title": "Carol of the Bells",
            "artist": "Artist",
            "composer": (
                "Katherine K. Davis, Henry Onorati, Harry Simeone, "
                "['Katherine K. Davis', 'Henry Onorati', 'Harry Simeone']"
            ),
        })
        assert extracted["composer"] == (
            "Katherine K. Davis, Henry Onorati, Harry Simeone"
        )

    def test_a_real_quoted_name_is_not_dropped(self):
        from services.scanning.metadata_extractor import extract_track_metadata

        extracted = extract_track_metadata({
            "id": "song-2",
            "title": "Song",
            "artist": "Artist",
            "composer": 'Tyler "T-Bone" Spencer, [Unknown]',
        })
        assert extracted["composer"] == 'Tyler "T-Bone" Spencer, [Unknown]'


class TestDebrisIsForcedPastDirtyRowProtection:
    def test_the_malformed_field_is_named_for_the_upsert(self):
        existing = {"composer": CORRUPTED}
        payload = {"composer": "Dion Rambo, Jacques Richmond"}
        assert rec.malformed_local_authority_fields(existing, payload) == ["composer"]

    def test_clean_local_values_force_nothing(self):
        existing = {"composer": "Dion Rambo, Jacques Richmond"}
        payload = {"composer": "Someone Else"}
        assert rec.malformed_local_authority_fields(existing, payload) == []

    def test_the_upsert_writes_the_clean_value_for_a_forced_field(self, monkeypatch):
        """The dirty-row CASE must not protect the debris forever."""
        import db.repositories.popularity_repository as repo

        seen: dict[str, str] = {}

        class _FakeResult:
            def fetchall(self):
                return []

        class _FakeSession:
            def execute(self, statement, params=None):
                seen["sql"] = str(statement)
                return _FakeResult()

        columns = {
            "id", "title", "composer",
            "local_tags_written_at", "metadata_dirty_for_navidrome",
            "navidrome_imported_at",
        }
        monkeypatch.setattr(repo, "get_tracks_table_columns", lambda session=None: columns)
        monkeypatch.setattr(
            repo, "get_tracks_table_column_types",
            lambda session=None: {column: "text" for column in columns},
        )

        repo._execute_save(_FakeSession(), {
            "_navidrome_sync": True,
            "id": "t1",
            "title": "Song",
            "composer": "Dion Rambo, Jacques Richmond",
            "_force_authority_fields": ["composer"],
        })

        sql = seen["sql"]
        assert "composer=EXCLUDED.composer" in sql
        assert "title=EXCLUDED.title" not in sql, (
            "a genuine local title correction on the same row must stay protected"
        )


class TestComposerIsRepairedOnWrite:
    def test_a_python_list_is_written_as_names_not_a_repr(self):
        text = _writer_names_text(["Dion Rambo", "Jacques Richmond"])
        assert text == "Dion Rambo, Jacques Richmond"
        assert "[" not in text and "'" not in text

    def test_a_repr_string_is_repaired(self):
        text = _writer_names_text("['Dion Rambo', 'Jacques Richmond']")
        assert text == "Dion Rambo, Jacques Richmond"

    def test_the_reported_corrupted_value_heals(self):
        text = _writer_names_text(CORRUPTED)
        assert text == "Dion Rambo, Jacques Richmond, D Rambo, J Richmond", text


class TestRecordingMbidIsNotTheReleaseTrackId:
    def test_the_file_tag_trackid_is_not_read_as_a_recording_id(self):
        """``musicbrainz_trackid`` is the RELEASE-TRACK id under Picard.

        The extractor returns the recording id under ``mbid`` and
        ``musicbrainz_trackid`` (``payload_builder`` derives ``recording_mbid``
        from those); it must NOT be the release-track id.
        """
        from services.scanning import metadata_extractor as me

        extracted = me.extract_track_metadata(
            {
                "id": "song-1", "title": "Song", "artist": "Artist",
                "musicBrainzId": "rec-1",
                "musicbrainz_trackid": "releasetrack-1",
            },
            get_song=None,
        )
        assert extracted["mbid"] == "rec-1"
        assert extracted["musicbrainz_trackid"] == "rec-1"
        assert "releasetrack-1" not in (
            extracted.get("mbid"), extracted.get("musicbrainz_trackid")
        )
