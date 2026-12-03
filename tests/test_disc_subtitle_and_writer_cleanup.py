"""Disc Subtitle album consistency + writer credit de-debris.

1. The album page must show a Disc Subtitle only when EVERY track agrees on one
   non-empty value; a per-disc medium title present on a subset of files must not
   label the whole album (reported: "Prospekt's March EP" on Viva la Vida tracks).
2. ``writer`` was snowballing escaped list-repr debris. The read path must parse
   JSON *and* Python reprs and drop debris fragments, matching the write path.
"""

from __future__ import annotations

import json

from routes.ui_routes import consistent_album_value
from services.metadata.tag_file_service import _writer_names_text
from services.scanning.metadata_extractor import _extract_writers, _normalize_people


class TestDiscSubtitleConsistency:
    def test_a_value_every_track_shares_is_shown(self):
        tracks = [{"discsubtitle": "Disc 1: The Storm"}] * 3
        assert consistent_album_value(tracks, "discsubtitle") == "Disc 1: The Storm"

    def test_a_value_on_only_some_tracks_is_not_shown(self):
        # THE REPORTED CASE: only the Prospekt's March disc carries the tag.
        tracks = [
            {"discsubtitle": ""},
            {"discsubtitle": "Prospekt's March EP"},
            {"discsubtitle": ""},
        ]
        assert consistent_album_value(tracks, "discsubtitle") is None

    def test_different_disc_subtitles_are_not_collapsed_into_one(self):
        tracks = [{"discsubtitle": "Disc 1"}, {"discsubtitle": "Disc 2"}]
        assert consistent_album_value(tracks, "discsubtitle") is None

    def test_empty_or_missing_matches_blank(self):
        assert consistent_album_value([{"discsubtitle": ""}, {"discsubtitle": None}], "discsubtitle") is None
        assert consistent_album_value([], "discsubtitle") is None


#: A representative slice of the reported corrupted writer value.
_DEBRIS = [
    "Johnson", "Vodinh", "Wantland",
    "['Hasek'", "'Johnson'", "'Vodinh'", "'Wantland'",
    '"[\'Hasek\'"', '"\'Johnson\'"', '"\'Vodinh\'"',
    "'[", "'Johnson", "'", '"', "'Hasek", "']", "']\"]", "Hasek",
]


class TestWriterDebrisCleanup:
    def test_the_debris_list_is_reduced_to_the_real_names(self):
        cleaned = _normalize_people(_DEBRIS)
        assert set(cleaned) == {"Johnson", "Vodinh", "Wantland", "Hasek"}
        for name in cleaned:
            assert "[" not in name and "]" not in name and "'" not in name and '"' not in name

    def test_a_json_array_is_parsed_as_names(self):
        assert _normalize_people('["A", "B"]') == ["A", "B"]

    def test_a_python_repr_is_parsed_not_split(self):
        # A past ``str(list)`` write left this on disk; it is not valid JSON.
        assert _normalize_people("['Dion Rambo', 'Jacques Richmond']") == [
            "Dion Rambo", "Jacques Richmond",
        ]

    def test_genuine_names_with_slash_ampersand_or_brackets_survive(self):
        assert _normalize_people("AC/DC, Petters & Peters") == ["AC/DC", "Petters & Peters"]
        assert _normalize_people(["[traditional]"]) == ["[traditional]"]

    def test_extract_writers_produces_clean_json(self):
        writers = _extract_writers({"writer": _DEBRIS})
        parsed = json.loads(json.dumps(writers))
        assert set(parsed) == {"Johnson", "Vodinh", "Wantland", "Hasek"}

    def test_the_write_path_renders_one_clean_comma_string(self):
        text = _writer_names_text(json.dumps(_DEBRIS))
        assert text == "Johnson, Vodinh, Wantland, Hasek"
