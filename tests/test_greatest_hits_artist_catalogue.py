"""Compilation comes from TYPE DATA only, never from the album name.

⭐⭐ WHAT CHANGED, AND WHY.

This file used to assert the OPPOSITE: that a title matching a greatest-hits
token ("Greatest Hits", "Best of …", "Singles", "The Collection", "Anthology",
bare "Hits") promoted an untagged album to ``is_compilation`` so it would rate on
the artist's catalogue.

That fallback existed for a real problem — a genuine best-of with an unmarked
MusicBrainz match was rated on the studio ladder and almost nothing reached 5★.
But the same token match also promoted real STUDIO albums:

    "Best of Both Worlds"    matched "best of"
    "The Best of Me"         matched "best of"
    "Collection"
    "ANThology"              (Alien Ant Farm — the reported case)

A wrong studio album rated on the artist-catalogue ladder INFLATES its scores;
a right compilation rated on the studio ladder merely caps them. The user chose
the quieter failure:

    "I'm happy to remove the manual lookup and ignore compilation with no
     musicbrainz data."

⚠️ SO THE RULE IS NOW: no type evidence -> not a compilation. A genuine
greatest-hits record with no MusicBrainz data is rated as a studio album until it
is enriched. That is a deliberate trade, not an oversight, and the tests below
pin it in both directions.

What is UNCHANGED and still tested here:
  * a real ``album+compilation`` type still routes to the artist catalogue;
  * Various-Artists identity still wins over everything;
  * the studio ladder still applies to a plain album;
  * ``is_greatest_hits`` survives as an INFORMATIONAL flag (it rates nothing).
"""

from __future__ import annotations

import pytest

#: Matches ``_DEFAULT_COMPILATION_ONLINE_CATALOGUE``: rank-percentile bands.
RULES = {
    "enabled": 1,
    "min_local_catalogue": 5,
    "rank_percentile_5star": 0.02,
    "rank_percentile_4star": 0.10,
    "rank_percentile_3star": 0.35,
    "rank_percentile_2star": 0.65,
    "min_catalogue_size": 5,
}

#: Titles the NAME heuristic still matches. Kept as a list because the flag that
#: reports them is still real — it just no longer decides anything.
GREATEST_HITS_TITLES = [
    "Greatest Hits",
    "Best of Feuerschwanz",
    "The Collection",
    "Anthology",
    "Singles",
    "Hits",
    "The Hits",
    "Hits (Deluxe)",
]


def _tracks(album, *, count=10, artist="Feuerschwanz"):
    return [
        {"title": f"Track {i}", "artist": artist, "album": album}
        for i in range(count)
    ]


def _album_context(
    album,
    *,
    artist="Feuerschwanz",
    album_artist=None,
    mb_type=None,
    tracks=None,
):
    from services.popularity.scan_hooks import prepare_album_context

    return prepare_album_context(
        artist=artist,
        album=album,
        tracks=tracks if tracks is not None else _tracks(album),
        album_artist=album_artist,
        musicbrainz_album_type=mb_type,
    )


def _hit_track(score, *, title="Mid Album Hit", album="Greatest Hits"):
    """A plausible track row; NOT a detected single, so no single floor can
    rescue it on the studio ladder — the rating must come from the catalogue."""
    return {
        "track_id": f"id-{title.lower().replace(' ', '-')}",
        "artist": "Feuerschwanz", "album": album, "title": title,
        "popularity_score": float(score), "final_score": float(score),
        "lastfm_listeners": int(score * 500),
        "listenbrainz_listens": int(score * 90),
        "lastfm_score": 60.0, "listenbrainz_score": 60.0,
        "is_single": False, "single_confidence": "",
        "single_sources": "", "is_live": False,
        "popularity_marked": False, "exclude_from_stats": False,
    }


# ===========================================================================
# 1. The name no longer classifies anything
# ===========================================================================


class TestTheTitleNoLongerPromotes:
    @pytest.mark.parametrize("title", GREATEST_HITS_TITLES)
    def test_a_hits_title_with_no_type_is_not_a_compilation(self, title):
        """⭐⭐ THE REMOVED FALLBACK.

        Every one of these used to be promoted. Now an untagged album is rated
        as the studio album it most likely is.
        """
        ctx = _album_context(title)

        assert ctx["is_compilation"] is False
        assert ctx["is_single_artist_compilation"] is False
        assert ctx["is_va_compilation"] is False

    def test_the_informational_flag_still_reports_the_title(self):
        """CONTROL: the DISPLAY flag is not the rating flag.

        ``is_greatest_hits`` remains accurate — it reports what the name looks
        like. Nothing consults it for rating any more, which is why it being
        True here does not make the album a compilation.
        """
        ctx = _album_context("Greatest Hits")

        assert ctx["is_greatest_hits"] is True
        assert ctx["is_compilation"] is False

    def test_a_studio_album_is_untouched(self):
        """CONTROL."""
        ctx = _album_context("Memento Mori")

        assert ctx["is_compilation"] is False
        assert ctx["is_single_artist_compilation"] is False
        assert ctx["is_greatest_hits"] is False

    def test_a_real_compilation_type_still_classifies(self):
        """CONTROL — the tagged path is what carries compilation now."""
        ctx = _album_context("Memento Mori", mb_type="album+compilation")

        assert ctx["is_compilation"] is True
        assert ctx["is_single_artist_compilation"] is True

    def test_a_plain_type_on_a_hits_title_stays_plain(self):
        """The type is authoritative in the OTHER direction too."""
        ctx = _album_context("Greatest Hits", mb_type="album")

        assert ctx["is_compilation"] is False

    def test_a_real_best_of_with_plain_tags_stays_plain(self):
        """A genuine best-of whose MusicBrainz and Spotify types agree on plain
        "album" is a studio album by the sources' own reckoning."""
        ctx = _album_context(
            "Fingerprints: The Best of Powderfinger 1994-2000",
            artist="Powderfinger", mb_type="album",
        )

        assert ctx["is_compilation"] is False


class TestVAAlwaysWins:
    """A Various-Artists record is classified by IDENTITY, not by name."""

    def test_a_va_folder_titled_greatest_hits_is_still_va(self):
        ctx = _album_context(
            "Greatest Hits", artist="Various Artists", album_artist="Various Artists"
        )

        assert ctx["is_va_compilation"] is True
        assert ctx["is_single_artist_compilation"] is False

    def test_the_four_artists_heuristic_still_wins(self):
        """Four credited artists, none of them the folder's artist."""
        tracks = [
            {"title": f"T{i}", "artist": f"Band {i}", "album": "Greatest Hits"}
            for i in range(4)
        ] + [{"title": "T4", "artist": "Band 0", "album": "Greatest Hits"}]

        ctx = _album_context("Greatest Hits", artist="Feuerschwanz", tracks=tracks)

        assert ctx["is_va_compilation"] is True
        assert ctx["is_single_artist_compilation"] is False


# ===========================================================================
# 2. The rating follows the TYPE, not the title
# ===========================================================================


class TestTheRatingFollowsTheType:
    """``_assign_stars`` receives the context's verdict."""

    #: The album sits at the TOP of its own band (95→90), so a track at 90.0 is
    #: ranked last on its own album. The artist's online chart is where it is
    #: the global #1 (rank 1 of 200 = top 0.5%).
    ALBUM_SCORES = [95.0, 94.0, 93.0, 92.0, 91.0, 90.0]

    def _assign(self, ctx, monkeypatch, track, *, artist_scores=None):
        import services.popularity.popularity_sources as ps
        from services.popularity.stages import finalise_stage as fs

        monkeypatch.setattr(
            "helpers.config_helpers.get_compilation_online_catalogue_config",
            lambda: RULES,
        )
        monkeypatch.setattr(
            ps, "get_online_artist_track_rank",
            lambda artist, title, lastfm_client=None: {
                "rank": 1, "total": 200, "percentile": 0.005,
                "listeners": 10_000, "top_listeners": 10_000,
                "source": "lastfm_artist_top_tracks",
            },
        )
        album_model = {
            "has_benchmark": True, "era": "peak",
            "catalog_cutoff": 95.0, "max_5star_slots": 4, "album_top_n": 3,
        }
        return fs._assign_stars(
            track, list(self.ALBUM_SCORES),
            list(self.ALBUM_SCORES if artist_scores is None else artist_scores),
            album_model=album_model,
            is_compilation=bool(ctx["is_compilation"]),
            is_va_compilation=bool(ctx["is_va_compilation"]),
        )

    def test_an_untagged_hits_title_rates_on_the_studio_ladder(self, monkeypatch):
        """⭐ THE CONSEQUENCE OF REMOVING THE FALLBACK.

        A genuine best-of with no type is now capped by the studio ladder: the
        track is last on its own album and below the catalog cutoff, so it
        cannot reach 5★ however popular the artist's chart says it is.

        This is the accepted trade. The alternative promoted real studio albums
        onto the artist-catalogue ladder, where every track is compared against
        the artist's WHOLE catalogue — inflating scores on albums that are not
        compilations at all.
        """
        ctx = _album_context("Greatest Hits")
        track = _hit_track(90.0, title="Global Hit")

        stars = self._assign(ctx, monkeypatch, track, artist_scores=[60.0, 55.0])

        assert stars < 5
        assert "_compilation_rating_mode" not in track

    def test_a_typed_compilation_rates_on_the_artist_catalogue(self, monkeypatch):
        """CONTROL — the behaviour the compilation branch exists FOR, reached
        the only way it can be now: through a real type tag."""
        ctx = _album_context("Memento Mori", mb_type="album+compilation")
        track = _hit_track(90.0, title="Catalogue Top", album="Memento Mori")

        stars = self._assign(
            ctx, monkeypatch, track,
            artist_scores=[90.0, 40.0, 38.0, 36.0, 34.0, 32.0, 30.0],
        )

        assert stars == 5, "a catalogue-top track on a tagged compilation reaches 5★"
        assert track["_compilation_rating_mode"] == "track_artist_catalogue"

    def test_a_thin_local_catalogue_goes_online(self, monkeypatch):
        """CONTROL — the thinness guard still works on the tagged path."""
        ctx = _album_context("Memento Mori", mb_type="album+compilation")
        track = _hit_track(90.0, title="Global Hit", album="Memento Mori")

        stars = self._assign(ctx, monkeypatch, track, artist_scores=[60.0, 55.0])

        assert stars == 5
        assert track["_compilation_rating_mode"] == "track_artist_online_catalogue"

    def test_a_healthy_local_catalogue_never_calls_online(self, monkeypatch):
        """COST CONTRACT — a well-represented artist is rated without the
        network."""
        import services.popularity.popularity_sources as ps

        calls: list[str] = []
        monkeypatch.setattr(
            "helpers.config_helpers.get_compilation_online_catalogue_config",
            lambda: RULES,
        )
        monkeypatch.setattr(
            ps, "get_online_artist_track_rank",
            lambda artist, title, lastfm_client=None: calls.append(title) or {
                "rank": 1, "total": 200, "percentile": 0.005,
                "listeners": 10_000, "top_listeners": 10_000,
                "source": "lastfm_artist_top_tracks",
            },
        )

        self._assign(
            _album_context("Memento Mori", mb_type="album+compilation"), monkeypatch,
            _hit_track(90.0, title="Catalogue Top", album="Memento Mori"),
            artist_scores=[90.0, 40.0, 38.0, 36.0, 34.0, 32.0, 30.0],
        )

        assert calls == [], "a healthy local catalogue must not go online"

    def test_a_plain_album_is_capped(self, monkeypatch):
        """CONTROL — the studio ladder, reached by a plain album or an untagged
        one alike."""
        ctx = _album_context("Memento Mori")
        track = _hit_track(90.0, album="Memento Mori")

        stars = self._assign(ctx, monkeypatch, track)

        assert stars < 5
        assert "_compilation_rating_mode" not in track, (
            "the studio ladder must not record a compilation rating mode"
        )


# ===========================================================================
# 3. The end-of-run finalise agrees with the live path
# ===========================================================================


class TestTheFinaliseFallbackAgrees:
    """``_resolve_compilation_flags`` is the FALLBACK path used by
    ``finalise_scan``'s grouping when no album context is at hand. It must reach
    the same verdict as ``prepare_album_context``, or an end-of-run finalise
    would re-rate an album differently from the scan that just posted it."""

    def _flags(self, album, *, album_artist="Feuerschwanz", type_text=""):
        from services.popularity.stages.finalise_stage import (
            _resolve_compilation_flags,
        )

        row = {
            "title": "Hit", "artist": "Feuerschwanz", "album": album,
            "album_artist": album_artist,
            "musicbrainz_album_type": type_text,
        }
        return _resolve_compilation_flags(
            album_results=[row], artist="Feuerschwanz", album=album
        )

    @pytest.mark.parametrize("title", GREATEST_HITS_TITLES)
    def test_a_tagless_hits_title_is_not_a_compilation(self, title):
        """The removed title rule is gone from BOTH readers, so they agree."""
        assert self._flags(title) == (False, False)

    def test_a_studio_album_is_not(self):
        """CONTROL."""
        assert self._flags("Memento Mori") == (False, False)

    def test_va_still_wins(self):
        """VA is identity evidence and is unaffected."""
        assert self._flags("Greatest Hits", album_artist="Various Artists") == (
            True, True,
        )

    def test_a_compilation_tag_still_wins(self):
        """CONTROL — the tagged path is unchanged."""
        assert self._flags("Memento Mori", type_text="album+compilation") == (
            True, False,
        )

    def test_a_plain_type_on_a_hits_title_stays_plain(self):
        assert self._flags("Greatest Hits", type_text="album") == (False, False)

    def test_a_classifier_failure_does_not_promote_by_name(self, monkeypatch):
        """⚠️ INVERTED FROM THE OLD EXPECTATION.

        This used to assert that a raising classifier still let the TITLE
        promote the album. There is no title rule to fall back to now, so the
        correct behaviour is the safe one: a failure yields "not a compilation"
        rather than inventing one from the name.
        """
        import services.catalog.album_classification_service as acs

        def _boom(*args, **kwargs):
            raise RuntimeError("classifier exploded")

        monkeypatch.setattr(acs, "classify_compilation_category", _boom)

        assert self._flags("Greatest Hits") == (False, False)
