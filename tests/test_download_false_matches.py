"""Regression tests: partial titles must not be accepted as matches.

Reported from the queue activity log:

    Manntra - Dance Macabre  →  downloaded "Manntra - 04 - Dance.mp3"
        (album "Oyka!" instead of "Wild Hunt")

"Dance" is a substring of "Dance Macabre", and 1 of 2 meaningful title words
matched, so the pipeline's title gate, metadata verifier, filename matcher and
queue scorer all accepted a different song by the same artist. The same bug
accepted "Would I Lie to You?" against "I Could Give You (A Mirror)" and
"The Fall" against "The Fall of Troy".

The legitimate on-disk candidate for
"Manntra feat. In Extremo - Name The Liar" also scored 43.0 (just under the 45
floor) because a core-title match did not award its title points; that is
pinned too.
"""

from __future__ import annotations

from services.downloads.download_pipeline_service import (
    _score_result,
    _select_best_result,
)
from services.downloads.match_engine import filename_matches_queue_item
from services.queue.queue_metadata_matcher import _title_similarity
from services.queue.queue_scoring import _score_soulseek_candidate


def _rich(filename: str) -> dict:
    return {
        "filename": filename,
        "bitrate": 320,
        "has_free_upload_slot": True,
        "queue_length": 0,
        "upload_speed": 2_000_000,
    }


class TestAutoSearchScoringRejectsPartialTitles:
    def test_single_word_candidate_does_not_match_longer_title(self) -> None:
        rejects: dict[str, int] = {}
        score = _score_result(
            _rich(r"NAS\Manntra\Oyka!\Manntra - 04 - Dance.mp3"),
            "Manntra",
            "Dance Macabre",
            "Wild Hunt",
            rejects=rejects,
        )
        assert score == 0.0
        assert rejects.get("title_mismatch") == 1

    def test_unrelated_title_with_common_stopwords_is_rejected(self) -> None:
        rejects: dict[str, int] = {}
        score = _score_result(
            _rich("Eurythmics - Would I Lie To You - 01 - I Could Give You (A Mirror).mp3"),
            "Eurythmics",
            "Would I Lie to You?",
            rejects=rejects,
        )
        assert score == 0.0
        assert rejects.get("title_mismatch") == 1

    def test_candidate_cannot_add_a_missing_word_to_a_short_title(self) -> None:
        # "The Fall of Troy" must not match the requested title "The Fall".
        rejects: dict[str, int] = {}
        score = _score_result(
            _rich("The Fall of Troy - Mukiltearth - 01 The Fall of Troy.mp3"),
            "The Fall of Troy",
            "The Fall",
            rejects=rejects,
        )
        assert score == 0.0
        assert rejects.get("title_mismatch") == 1

    def test_correct_song_is_still_selected_over_the_wrong_one(self) -> None:
        pool = [
            _rich(r"NAS\Manntra\Oyka!\Manntra - 04 - Dance.mp3"),
            _rich(r"NAS\Manntra\Wild Hunt\04 - Dance Macabre.mp3"),
        ]
        best = _select_best_result(pool, "Manntra", "Dance Macabre", "Wild Hunt")
        assert best is not None
        assert best["filename"].endswith("Dance Macabre.mp3")


class TestLegitimateCoreTitleMatchStillScores:
    def test_featured_candidate_clears_the_floor(self) -> None:
        from services.downloads.download_pipeline_service import _parse_filename_parts

        filename = r"NAS\Manntra\Singles\07 - Name The Liar (feat. In Extremo).mp3"
        score = _score_result(
            _rich(filename),
            "Manntra feat. In Extremo",
            "Name The Liar",
            "Wild Hunt",
        )
        assert _parse_filename_parts(filename)["title"].startswith("Name The Liar")
        assert score >= 45.0


class TestCompletionVerificationRejectsPartialTitles:
    def test_metadata_title_similarity_rejects_strict_subset(self) -> None:
        assert _title_similarity("dance", "dance macabre") == 0.0
        assert _title_similarity("dance macabre", "dance macabre") == 1.0

    def test_metadata_matcher_rejects_wrong_title_tag(self, monkeypatch) -> None:
        from services.queue import queue_metadata_matcher as qmm

        monkeypatch.setattr(
            qmm,
            "read_mp3_metadata",
            lambda _p: {
                "title": "Dance",
                "artist": "Manntra",
                "album_artist": "Manntra",
                "album": "Oyka!",
            },
        )
        detail: dict = {}
        verdict = qmm._metadata_matches_queue_item(
            "/music/Manntra/Oyka!/Manntra - 04 - Dance.mp3",
            {
                "artist": "Manntra",
                "album_artist": "Manntra",
                "title": "Dance Macabre",
                "album": "Wild Hunt",
            },
            detail=detail,
        )
        assert verdict is False
        assert detail.get("reason") == "title_mismatch"

    def test_metadata_matcher_still_accepts_exact_title_tag(self, monkeypatch) -> None:
        from services.queue import queue_metadata_matcher as qmm

        monkeypatch.setattr(
            qmm,
            "read_mp3_metadata",
            lambda _p: {
                "title": "Dance Macabre",
                "artist": "Manntra",
                "album_artist": "Manntra",
                "album": "Wild Hunt",
            },
        )
        verdict = qmm._metadata_matches_queue_item(
            "/music/Manntra/Wild Hunt/04 - Dance Macabre.mp3",
            {
                "artist": "Manntra",
                "album_artist": "Manntra",
                "title": "Dance Macabre",
                "album": "Wild Hunt",
            },
        )
        assert verdict is True


class TestDownstreamFilenameAndQueueScoring:
    def test_queue_scorer_rejects_partial_title(self) -> None:
        item = {"artist": "Manntra", "title": "Dance Macabre", "album": "Wild Hunt"}
        assert _score_soulseek_candidate(
            "/music/Manntra/Oyka!/Manntra - 04 - Dance.mp3", item
        ) == 0.0
        assert _score_soulseek_candidate(
            "/music/Manntra/Wild Hunt/04 - Dance Macabre.mp3", item
        ) > 0.0

    def test_filename_matcher_rejects_partial_title(self) -> None:
        item = {"artist": "Manntra", "title": "Dance Macabre", "album": "Wild Hunt"}
        assert filename_matches_queue_item(
            "/music/Manntra/Oyka!/Manntra - 04 - Dance.mp3", item
        ) is False
        assert filename_matches_queue_item(
            "/music/Manntra/Wild Hunt/04 - Dance Macabre.mp3", item
        ) is True

    def test_matching_file_scan_requires_all_title_words(self) -> None:
        from services.downloads.download_completion_service import (
            _matching_file_exists_unconfirmed,
        )

        item = {"artist": "Manntra", "title": "Dance Macabre"}
        fs_files = [
            {"rel_path": "Manntra - 04 - Dance.mp3"},
            {"rel_path": "Manntra - 04 - Dance Macabre.mp3"},
        ]
        found = _matching_file_exists_unconfirmed(item, fs_files, "/downloads")
        assert found is not None
        assert found.endswith("Dance Macabre.mp3")
