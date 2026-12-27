"""The popularity report must expose the diagnostics behind its scores."""

from __future__ import annotations

from services.popularity import popularity_report_service as svc


def test_v2_diagnostic_columns_are_written_not_just_headed():
    """Reported: the CSV had v2_* headers but every cell was blank."""
    v2_columns = {
        "v2_stars", "v2_reason", "v2_diagnostic", "v2_catalogue_percentile",
        "v2_album_percentile", "v2_album_tier", "v2_adjusted_score",
        "v2_single_confidence", "v2_five_star_route",
    }
    assert v2_columns <= set(svc.POPULARITY_REPORT_COLUMNS)
    select_block = svc._POPULARITY_REPORT_SELECT.split("FROM tracks")[0]
    selected = {
        name.strip()
        for name in select_block.replace("SELECT", "").split(",")
        if name.strip()
    }
    assert v2_columns <= selected, (
        "v2_* headers without SELECT columns export as empty cells"
    )


def test_every_report_column_has_an_explicit_source_map():
    assert set(svc.POPULARITY_REPORT_COLUMN_SOURCES) == set(
        svc.POPULARITY_REPORT_COLUMNS
    )
    for column, entry in svc.POPULARITY_REPORT_COLUMN_SOURCES.items():
        assert entry.get("sql"), column
        assert entry.get("authoritative"), column


def test_genres_column_is_documented_as_final_generated_output():
    entry = svc.POPULARITY_REPORT_COLUMN_SOURCES["genres"]
    assert "tracks.genres" in entry["sql"]
    assert "FINAL genre output" in entry["authoritative"]
    assert "genre_source" in entry["authoritative"]


def test_built_report_writes_v2_values(db_session):
    from sqlalchemy import text
    import csv
    import io

    db_session.execute(text("DELETE FROM tracks"))
    db_session.execute(
        text(
            "INSERT INTO tracks (id, title, artist, album, album_artist, stars,"
            " v2_stars, v2_reason, v2_diagnostic, v2_five_star_route)"
            " VALUES ('v2-row', 'Song', 'Artist', 'Album', 'Artist', 4, 5,"
            " 'CATALOGUE_STANDOUT', 'OK', 'CATALOGUE_STANDOUT')"
        )
    )
    db_session.commit()
    rows = list(csv.DictReader(io.StringIO(svc.build_popularity_report())))
    assert rows[0]["v2_stars"] == "5"
    assert rows[0]["v2_reason"] == "CATALOGUE_STANDOUT"
    assert rows[0]["v2_five_star_route"] == "CATALOGUE_STANDOUT"
    db_session.execute(text("DELETE FROM tracks"))
    db_session.commit()


def test_report_exposes_raw_score_duration_and_exclusion_diagnostics():
    columns = set(svc.POPULARITY_REPORT_COLUMNS)
    assert {
        "raw_score",
        "duration",
        "exclude_from_stats",
        "lastfm_playcount_available",
    } <= columns


def test_every_new_report_column_is_actually_selected():
    select_block = svc._POPULARITY_REPORT_SELECT.split("FROM tracks")[0]
    selected = {
        name.strip()
        for name in select_block.replace("SELECT", "").split(",")
        if name.strip()
    }
    assert {
        "raw_score",
        "duration",
        "exclude_from_stats",
        "lastfm_playcount_available",
    } <= selected
    # ⚠️ ``id`` is a JOIN KEY, not a report column: the playlist-membership map
    # is keyed by track id, and the value is written under
    # ``playlists_included_in``. Every OTHER selected name must be a column the
    # report actually writes, or the query is pulling data nothing reads.
    non_report_keys = {"id"}
    assert (selected - non_report_keys) <= set(svc.POPULARITY_REPORT_COLUMNS)


def test_matching_features_are_written_and_formatted():
    import csv
    import io

    matching_columns = {
        "artist_country",
        "recording_mbid",
        "canonical_song_id",
        "musicbrainz_workid",
        "version_class",
        "is_cover",
        "is_remix",
        "alternate_take",
        "rating_manual",
        "mood",
        "mood_confidence",
        "mood_source",
        "mood_last_updated",
        "bpm",
        "danceability",
        "essentia_genres",
        "essentia_last_updated",
    }
    assert matching_columns <= set(svc.POPULARITY_REPORT_COLUMNS)
    select_block = svc._POPULARITY_REPORT_SELECT.split("FROM tracks")[0]
    selected = {
        name.strip()
        for name in select_block.replace("SELECT", "").split(",")
        if name.strip()
    }
    assert matching_columns <= selected

    from sqlalchemy import text
    from db.engine import db_session as _db_session

    with _db_session() as session:
        session.execute(text("DELETE FROM tracks"))
        session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, stars, "
                "artist_country, recording_mbid, canonical_song_id, musicbrainz_workid, version_class, "
                "is_cover, is_remix, alternate_take, rating_manual, "
                "mood, mood_confidence, mood_source, bpm, danceability, "
                "essentia_genres) VALUES "
                "('match-1', 'Song', 'Artist', 'Album', 'Artist', 5, 'Germany', "
                "'rec-1', 'canon-1', 'work-1', 'studio', "
                "1, 0, 0, 1, 'Dark; Melancholic', 0.82, 'essentia', 92.5, 0.44, "
                "'[\"Gothic Metal\", \"Darkwave\"]')"
            )
        )
        session.commit()

    try:
        rows = list(csv.DictReader(io.StringIO(svc.build_popularity_report())))
    finally:
        with _db_session() as session:
            session.execute(text("DELETE FROM tracks"))
            session.commit()

    row = rows[0]
    assert row["artist_country"] == "Germany"
    assert row["recording_mbid"] == "rec-1"
    assert row["canonical_song_id"] == "canon-1"
    assert row["musicbrainz_workid"] == "work-1"
    assert row["version_class"] == "studio"
    assert row["is_cover"] == "1"
    assert row["mood"] == "Dark; Melancholic"
    assert row["mood_confidence"] == "0.82"
    assert row["mood_source"] == "essentia"
    assert row["bpm"] == "92.5"
    assert row["danceability"] == "0.44"
    assert row["essentia_genres"] == "Gothic Metal; Darkwave"


def test_report_lists_every_genre_source_and_the_final_genre():
    """The config-page export must show where a track's genre came from."""
    columns = set(svc.POPULARITY_REPORT_COLUMNS)
    assert {
        "listenbrainz_genres",
        "musicbrainz_genres",
        "lastfm_tags",
        "discogs_genres",
        "genres",
    } <= columns

    select_block = svc._POPULARITY_REPORT_SELECT.split("FROM tracks")[0]
    selected = {
        name.strip()
        for name in select_block.replace("SELECT", "").split(",")
        if name.strip()
    }
    assert {
        "listenbrainz_genres",
        "musicbrainz_genres",
        "lastfm_tags",
        "discogs_genres",
        "genres",
    } <= selected


def test_genre_lists_are_written_as_one_delimited_cell():
    """A JSONB list off psycopg must not land in the CSV as a Python repr."""
    assert svc._genre_cell(["Rock", "Pop"]) == "Rock; Pop"
    assert svc._genre_cell('["Rock", "Pop"]') == "Rock; Pop"
    assert svc._genre_cell("Rock, Pop") == "Rock; Pop"
    assert svc._genre_cell(None) == ""
    assert svc._genre_cell("alternative rock; post-hardcore") == (
        "Alternative Rock; Post-Hardcore"
    )


def test_genre_output_markers_are_canonically_cased_and_deduped():
    from services.popularity import popularity_report_service as svc

    assert svc._genre_output_markers_cell(
        {"genres": "cover; Cover; live; acoustic; instrumental; spoken word"}
    ) == "Cover; Live; Acoustic; Instrumental"


class TestTheMusicBrainzIdDiagnostic:
    def test_an_album_with_multiple_release_ids_is_flagged(self):
        assert svc._mb_id_diagnostic(
            {"musicbrainz_albumid": "a"},
            album_has_multiple_releases=True,
        ) == "album_has_multiple_releases"

    def test_a_release_id_in_the_group_column_is_flagged(self):
        assert svc._mb_id_diagnostic({
            "musicbrainz_albumid": "c1fd5078-c940-3bc1-8102-fe83a56c4ef0",
            "musicbrainz_releasegroupid": "c1fd5078-c940-3bc1-8102-fe83a56c4ef0",
        }) == "release_equals_group"

    def test_a_compilation_track_using_the_album_artist_id_is_flagged(self):
        assert svc._mb_id_diagnostic({
            "album_artist": "Various Artists",
            "musicbrainz_albumartistid": "89ad4ac3-39f7-470e-963a-56509c546377",
            "musicbrainz_artistid": "89ad4ac3-39f7-470e-963a-56509c546377",
        }) == "artist_is_album_artist"

    def test_a_lead_artist_matching_the_album_artist_is_fine(self):
        assert svc._mb_id_diagnostic({
            "album_artist": "Korn",
            "musicbrainz_albumartistid": "a1",
            "musicbrainz_artistid": "a1",
        }) == ""

    def test_a_healthy_compilation_is_fine(self):
        assert svc._mb_id_diagnostic({
            "album_artist": "Various Artists",
            "musicbrainz_albumartistid": "va-id",
            "musicbrainz_artistid": "vitro-id",
            "musicbrainz_albumid": "release-1",
            "musicbrainz_releasegroupid": "group-1",
        }) == ""


class TestTheScoreDiagnostic:
    """The audit's highest-value score/popularity disagreements."""

    def test_a_famous_track_with_a_low_score_is_flagged(self):
        assert svc._score_diagnostic({
            "final_score": 9.19,
            "lastfm_listeners": 835_000,
            "listenbrainz_listens": 2_000,
            "is_live": 0,
            "exclude_from_stats": False,
        }) == "popular_but_low_score"

    def test_a_famous_track_with_a_low_score_is_flagged_on_listenbrainz_alone(self):
        """Last.fm is removed from scoring; ListenBrainz is the remaining signal."""
        assert svc._score_diagnostic({
            "final_score": 9.19,
            "lastfm_listeners": 0,
            "listenbrainz_listens": 163_448,
            "is_live": 0,
            "exclude_from_stats": False,
        }) == "popular_but_low_score"

    def test_a_high_score_with_no_evidence_is_flagged(self):
        assert svc._score_diagnostic({
            "final_score": 95.0,
            "lastfm_listeners": 0,
            "listenbrainz_listens": 0,
            "is_live": 0,
            "exclude_from_stats": False,
        }) == "high_score_low_evidence"

    def test_live_and_excluded_rows_are_not_flagged(self):
        row = {
            "final_score": 0,
            "lastfm_listeners": 500_000,
            "listenbrainz_listens": 0,
            "is_live": 1,
            "exclude_from_stats": False,
        }
        assert svc._score_diagnostic(row) == ""
        assert svc._score_diagnostic({**row, "is_live": 0, "exclude_from_stats": True}) == ""

    def test_an_ordinary_row_is_blank(self):
        assert svc._score_diagnostic({
            "final_score": 55.0,
            "lastfm_listeners": 50_000,
            "listenbrainz_listens": 500,
            "is_live": 0,
            "exclude_from_stats": False,
        }) == ""

    def test_the_column_is_reported(self):
        assert "score_diagnostic" in svc.POPULARITY_REPORT_COLUMNS


class TestTheGenreDiagnostics:
    """Genre hygiene flags, added after the 65k-track collection review.

    The review asked for two things the report could not answer:

    * "798 tracks without a final genre … would be worth putting into a
      diagnostic queue rather than silently ignoring them";
    * a hard threshold for "more than eight final genres", which is the
      signature of an album-level blend written onto a compilation track.
    """

    def _row(self, **overrides):
        base = {
            "final_score": 55.0,
            "raw_score": 55.0,
            "lastfm_listeners": 50_000,
            "listenbrainz_listens": 500,
            "is_live": 0,
            "exclude_from_stats": False,
            "genres": "Rock, Alternative Rock",
        }
        base.update(overrides)
        return base

    def test_a_track_with_no_genres_is_flagged(self):
        assert svc._score_diagnostic(self._row(genres="")) == "no_genres"
        assert svc._score_diagnostic(self._row(genres=None)) == "no_genres"

    def test_performance_markers_alone_are_not_reported_as_genre_less(self):
        """CONTROL: "Cover, Live" is not a genre, but it is not a MISSING genre.

        The pool drops markers, so a markers-only row has an empty pool. Reporting
        that as ``no_genres`` conflated it with a row whose column is genuinely
        blank: on the reviewed collection it produced 3,899 flags against 775
        empty columns, hiding the rows the review actually asked for in noise.
        """
        assert svc._score_diagnostic(self._row(genres="Cover, Live")) == "markers_only"
        assert svc._score_diagnostic(
            self._row(genres="Christmas; Cover; Holiday")
        ) == "markers_only"

    def test_an_empty_column_is_still_no_genres(self):
        """The genuine case the review asked to review stays reported as such."""
        assert svc._score_diagnostic(self._row(genres="")) == "no_genres"
        assert svc._score_diagnostic(self._row(genres=None)) == "no_genres"
        assert svc._score_diagnostic(self._row(genres="   ")) == "no_genres"

    def test_a_normal_track_is_not_flagged(self):
        """CONTROL: the flags must not fire on the overwhelming majority."""
        assert svc._score_diagnostic(self._row()) == ""

    # ── too_many_genres ────────────────────────────────────────────────
    #
    # ⭐⭐ THIS FLAG WAS DEAD CODE. It compared the CLAMPED pool, which
    # ``playlist_pool_genres`` caps at MAX_POOL_GENRES (8), so ``len(pool) > 8``
    # could never be true. A row carrying 25 stored genres produced no
    # diagnostic at all — exactly the stale album-level blend (written before
    # 968c10d1) the review wanted made findable when it asked for "a hard
    # diagnostic threshold for more than eight final genres".
    #
    # The threshold now reads the RAW column. The clamp is a playlist-safety
    # measure and must not also decide what "implausibly large" means.

    _BLOATED = (
        "Chiptune; Field Recording; Noisecore; Hip Hop; Electronic; Dungeon "
        "Synth; Experimental; Free Improvisation; Non-Music; Jazz; Phonk; "
        "Parody; Rock; Black Metal; Heavy; Energetic; Melodic"
    )

    def test_a_row_storing_more_than_eight_genres_is_flagged(self):
        """The reported defect: 25 stored genres used to report NOTHING."""
        assert "too_many_genres" in svc._score_diagnostic(
            self._row(genres=self._BLOATED)
        )

    def test_the_threshold_is_the_stored_count_not_the_clamped_pool(self):
        """WHY IT WAS DEAD: the pool is clamped to 8 before the comparison."""
        from services.enrichment.genre_aggregation_service import (
            MAX_POOL_GENRES,
            playlist_pool_genres,
        )

        assert len(playlist_pool_genres(self._BLOATED)) <= MAX_POOL_GENRES, (
            "the clamp is why a pool-based threshold can never exceed itself"
        )
        stored = [t for t in self._BLOATED.split(";") if t.strip()]
        assert len(stored) > MAX_POOL_GENRES

    def test_a_comma_separated_column_is_counted_too(self):
        """Real exports carry both separators; the count must not miss one."""
        assert "too_many_genres" in svc._score_diagnostic(
            self._row(genres="Rock, Pop, Jazz, Blues, Soul, Funk, Disco, Ska, Punk")
        )

    def test_exactly_eight_genres_is_not_flagged(self):
        """CONTROL: the boundary is MORE than eight, per the review."""
        eight = "Rock; Pop; Jazz; Blues; Soul; Funk; Disco; Ska"
        assert "too_many_genres" not in svc._score_diagnostic(
            self._row(genres=eight)
        )

    def test_nine_genres_is_flagged(self):
        """CONTROL: one past the boundary."""
        assert "too_many_genres" in svc._score_diagnostic(
            self._row(genres="Rock; Pop; Jazz; Blues; Soul; Funk; Disco; Ska; Punk")
        )

    def test_a_row_without_the_column_is_not_accused_of_having_no_genres(self):
        """⚠️ A unit fixture that never set ``genres`` is not evidence.

        The report's SELECT always includes the column, so a real row missing it
        means "no genre resolved". A minimal test row means nothing at all, and
        flagging it made every existing diagnostics test fail.
        """
        row = {
            "final_score": 55.0,
            "lastfm_listeners": 50_000,
            "listenbrainz_listens": 500,
            "is_live": 0,
            "exclude_from_stats": False,
        }
        assert svc._score_diagnostic(row) == ""

    def test_a_final_score_far_above_raw_is_flagged(self):
        """The review could not tell WHY these happen; the flag makes them
        findable so the reason can be recorded."""
        assert "final_much_above_raw" in svc._score_diagnostic(
            self._row(raw_score=40.0, final_score=72.6)
        )

    def test_a_small_raw_to_final_gap_is_not_flagged(self):
        """CONTROL: the normal remap moves the score a few points."""
        assert svc._score_diagnostic(
            self._row(raw_score=51.9, final_score=50.0)
        ) == ""
        assert svc._score_diagnostic(
            self._row(raw_score=50.0, final_score=64.0)
        ) == ""

    def test_flags_combine_rather_than_mask_each_other(self):
        """A row can be both famous-and-mis-scored and genre-less; the cell has
        to carry both or the operator fixes one and finds the other later."""
        cell = svc._score_diagnostic(
            self._row(
                genres="",
                final_score=9.19,
                lastfm_listeners=835_000,
                listenbrainz_listens=2_000,
            )
        )
        assert "popular_but_low_score" in cell
        assert "no_genres" in cell

