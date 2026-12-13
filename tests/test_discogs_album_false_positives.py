"""Regression tests: Discogs must not confirm every album track as a single.

Reproduces the Soilwork "Övergivenheten" scan, where all 14 tracks were flagged
with a Discogs source (only the title track is a genuine Discogs single):

1. The split-single similarity branch returned 0.95 for ANY slash-less title —
   the "primary side" of a title without " / " IS the whole title, so every
   track matched the first single/EP candidate (e.g. "Is It in Your Darkness"
   matched the "Departure Plan / Rejection Role" promo single).
2. The format check accepted any row containing the substring "single"/"ep"
   without rejecting Album/LP rows, and never handled Discogs' comma-joined
   STRING formats (the artist-releases endpoint returns "CD, Single, Enh",
   not a list) — so singles on the artist page were invisible.
3. A fuzzy/unverified Discogs match still marked the track as a single. Discogs
   now confirms a single only on a near-exact VERIFIED match (high band), or
   on an unverified global-search match in the MEDIUM band (deliberate
   2026-09-05 design — capped below full confidence so it can never be
   definitive or short-circuit the remaining detection arms).
"""

from __future__ import annotations

from services.enrichment.discogs_service import (
    DiscogsService,
    calculate_discogs_confidence,
    _discogs_title_similarity,
)


def _svc() -> DiscogsService:
    return DiscogsService(token="test-token", http_client=None, enabled=True)


# ── Realistic catalogue mirroring the Soilwork artist page ──────────────────
# release rows from the artist-releases endpoint carry format as a comma-joined
# STRING; resolved master rows carry it as a list of descriptor strings plus a
# track count (both shapes are handled by ``_scan_releases``).
_CATALOGUE = [
    {"title": "Steel Bath Suicide", "format": ["CD", "Album"], "track_count": 11, "role": "Main"},
    {"title": "Övergivenheten", "format": ["Vinyl", "LP", "Album"], "track_count": 14, "role": "Main"},
    {"title": "Övergivenheten ", "format": ["File", "AAC", "Single", "Stereo"], "track_count": 1, "role": "Main"},
    {"title": "Beyond The Infinite", "format": ["CD", "EP"], "track_count": 5, "role": "Main"},
    {"title": "Departure Plan / Rejection Role", "format": ["CD", "Single", "Promo"], "track_count": 2, "role": "Main"},
    {"title": "Nerve", "format": "CD, Maxi, Promo", "role": "Main"},
    {"title": "Underworld", "format": "4xFile, MP3, EP", "role": "Main"},
    {"title": "Figure Number Five / Natural Born Chaos",
     "format": ["Vinyl", "LP", "Album", "Compilation"], "track_count": 23, "role": "Main"},
]

_TRACKS = [
    "Valleys of Gloam", "Övergivenheten", "Nous sommes la guerre", "Dreams of Nowhere",
    "Is It in Your Darkness", "Electric Again", "Morgongåva/Stormfågel", "Vultures",
    "Harvest Spine", "This Godless Universe", "Golgata", "The Everlasting Flame",
]


class TestAlbumTracksNotFlaggedAsSingles:
    """The core false-positive fix: deep album cuts get no Discogs confirmation."""

    def test_deep_cuts_do_not_match_any_single(self):
        svc = _svc()
        for title in (
            "Is It in Your Darkness", "Electric Again", "Vultures", "Golgata",
            "The Everlasting Flame", "Harvest Spine",
        ):
            status = svc._scan_releases(title, _CATALOGUE, artist_verified=True)
            assert status is None, f"{title!r} should not match a Discogs single"

    def test_genuine_title_track_single_still_confirms(self):
        svc = _svc()
        status = svc._scan_releases("Övergivenheten", _CATALOGUE, artist_verified=True)
        assert status is not None
        assert status["is_single"] is True
        assert "single" in status["format"]

    def test_album_row_never_confirms_even_on_containment(self):
        # An album whose title contains the track title must still be rejected —
        # a 14-track LP is structural proof it is not a single.
        svc = _svc()
        catalogue = [
            {"title": "A Predator's Portrait", "format": ["CD", "Album"], "track_count": 10, "role": "Main"},
        ]
        status = svc._scan_releases("Predator", catalogue, artist_verified=True)
        assert status is None


class TestStringFormatHandling:
    """Artist-releases rows carry format as a comma-joined string."""

    def test_string_format_single_is_detected(self):
        svc = _svc()
        catalogue = [{"title": "Valleys of Gloam", "format": "File, MP3, Single", "role": "Main"}]
        status = svc._scan_releases("Valleys of Gloam", catalogue, artist_verified=True)
        assert status is not None
        assert status["is_single"] is True

    def test_string_format_promo_is_detected_as_promo(self):
        svc = _svc()
        catalogue = [{"title": "Nerve", "format": "CD, Maxi, Promo", "role": "Main"}]
        status = svc._scan_releases("Nerve", catalogue, artist_verified=True)
        assert status is not None
        assert status["is_promo"] is True

    def test_album_rejected_when_format_is_a_string(self):
        svc = _svc()
        catalogue = [{"title": "Övergivenheten", "format": "CD, Album", "role": "Main"}]
        status = svc._scan_releases("Övergivenheten", catalogue, artist_verified=True)
        assert status is None


class TestSplitSingleSimilarity:
    """Slash-less titles must never borrow the split-single 0.95 shortcut."""

    def test_slash_less_title_does_not_match_split_single(self):
        sim = _discogs_title_similarity("Is It in Your Darkness", "Departure Plan / Rejection Role")
        assert sim < 0.75

    def test_split_primary_side_still_matches(self):
        assert _discogs_title_similarity("Departure Plan", "Departure Plan / Rejection Role") >= 0.95
        assert _discogs_title_similarity(
            "They're All Around Us / New Way Boy", "They're All Around Us"
        ) >= 0.95


class TestPartNumberVariants:
    """A sequel is not a title variant.

    Reported: every track on blink-182's ONE MORE TIME… (2023) was flagged as a
    high-confidence single. "Anthem Part Two"'s old single scored ~0.95 against
    the album's "Anthem Part 3", and its 2019 release year then read as a
    pre-album single. The part marker must agree.
    """

    def test_a_different_part_number_does_not_match(self):
        assert _discogs_title_similarity("Anthem Part 3", "Anthem Part Two") == 0.0
        assert _discogs_title_similarity("Anthem Part 3", "Anthem Pt. II") == 0.0

    def test_a_bare_title_is_not_the_sequel(self):
        assert _discogs_title_similarity("Anthem Part 3", "Anthem") == 0.0

    def test_the_same_part_number_still_matches(self):
        assert _discogs_title_similarity("Anthem Part 3", "Anthem Part 3") == 1.0
        assert _discogs_title_similarity(
            "Anthem Part 3 (Remastered)", "Anthem Part 3"
        ) == 1.0


class _FakeDiscogsHttp:
    """Only the release-detail call the tracklist gate makes."""

    def __init__(self, details):
        self.details = details
        self.calls: list[str] = []

    def get_release(self, release_id, timeout=10.0):
        self.calls.append(str(release_id))
        return self.details.get(str(release_id), {})


def _tracklist_svc(details):
    return DiscogsService(
        token="test-token", http_client=_FakeDiscogsHttp(details), enabled=True
    )


_OMT_CATALOGUE = [
    {
        "id": "10", "title": "Anthem Part Two", "format": ["CD", "Single"],
        "track_count": 2, "role": "Main",
    },
    {
        "id": "11", "title": "Dance With Me Tonight", "format": ["CD", "Single"],
        "track_count": 1, "role": "Main",
    },
    {
        "id": "12", "title": "Edging", "format": ["CD", "Single"],
        "track_count": 1, "role": "Main",
    },
    {
        "id": "13", "title": "All In My Head / No Fun",
        "format": ["File", "FLAC", "Single"], "track_count": 2, "role": "Main",
    },
    {
        "id": "14", "title": "One More Time",
        "format": ["CDr", "Single", "Promo"], "track_count": 1, "role": "Main",
    },
]

_OMT_DETAILS = {
    "10": {"tracklist": [{"title": "Anthem Part Two"}, {"title": "Anthem"}]},
    "11": {"tracklist": [{"title": "Another Song"}]},
    "12": {"tracklist": [{"title": "Edging"}]},
    "13": {"tracklist": [{"title": "All In My Head"}, {"title": "No Fun"}]},
    "14": {"tracklist": [{"title": "One More Time"}]},
}


class TestReleaseTracklistVerification:
    """A release TITLE is not a tracklist.

    The artist-releases endpoint carries no tracklist, so a release whose title
    merely resembles the track used to be accepted. A fuzzy title match now
    requires the release detail's tracklist to actually contain the track.
    """

    def test_a_fuzzy_title_without_the_track_is_rejected(self):
        svc = _tracklist_svc(_OMT_DETAILS)
        assert svc._scan_releases(
            "Dance With Me", _OMT_CATALOGUE, artist_verified=True
        ) is None

    def test_a_split_single_whose_tracklist_contains_the_track_is_accepted(self):
        svc = _tracklist_svc(_OMT_DETAILS)
        status = svc._scan_releases(
            "All In My Head", _OMT_CATALOGUE, artist_verified=True
        )
        assert status is not None
        assert status["is_single"] is True

    def test_an_exact_single_still_confirms(self):
        svc = _tracklist_svc(_OMT_DETAILS)
        status = svc._scan_releases("Edging", _OMT_CATALOGUE, artist_verified=True)
        assert status is not None
        assert status["is_single"] is True

    def test_an_unreadable_tracklist_rejects_a_fuzzy_match(self):
        svc = _tracklist_svc({})  # get_release returns {}
        assert svc._scan_releases(
            "Dance With Me", _OMT_CATALOGUE, artist_verified=True
        ) is None

    def test_the_same_release_detail_is_reused_for_every_track(self):
        http = _FakeDiscogsHttp(_OMT_DETAILS)
        svc = DiscogsService(token="test-token", http_client=http, enabled=True)
        svc._scan_releases("Dance With Me", _OMT_CATALOGUE, artist_verified=True)
        svc._scan_releases("Dance With Me", _OMT_CATALOGUE, artist_verified=True)
        assert http.calls.count("11") <= 1, "the release detail was fetched twice"


class TestBlink182OneMoreTimeCatalogue:
    """The real Discogs singles for ONE MORE TIME…, per the artist page.

    The 2023 album has only six Discogs singles: Edging, One More Time,
    More Than You Know, All In My Head, No Fun and Can't Go Back. Every other
    track is a deep cut; the old fuzzy matcher credited them to older singles
    (e.g. "Anthem Part Two") and the report showed 24 high-confidence singles.
    """

    _CATALOGUE = [
        {"id": "20", "title": "Edging", "format": ["File", "Single"],
         "track_count": 1, "role": "Main"},
        {"id": "21", "title": "One More Time",
         "format": ["CDr", "Single", "Promo"], "track_count": 1, "role": "Main"},
        {"id": "22", "title": "More Than You Know", "format": ["File", "Single"],
         "track_count": 1, "role": "Main"},
        {"id": "23", "title": "All In My Head / No Fun",
         "format": ["File", "FLAC", "Single"], "track_count": 2, "role": "Main"},
        {"id": "24", "title": "No Fun", "format": ["CDr", "Single", "Promo"],
         "track_count": 1, "role": "Main"},
        {"id": "25", "title": "Can't Go Back",
         "format": ["CDr", "Single", "Promo"], "track_count": 1, "role": "Main"},
        # An older single with a NEARLY identical title — the source of the
        # false "Anthem Part 3" match.
        {"id": "26", "title": "Anthem Part Two", "format": ["CD", "Single"],
         "track_count": 2, "role": "Main"},
        # A release title that merely contains the deep cut's title, but whose
        # tracklist does not contain it.
        {"id": "27", "title": "Dance With Me Tonight", "format": ["CD", "Single"],
         "track_count": 1, "role": "Main"},
    ]
    _DETAILS = {
        "20": {"tracklist": [{"title": "Edging"}]},
        "21": {"tracklist": [{"title": "One More Time"}]},
        "22": {"tracklist": [{"title": "More Than You Know"}]},
        "23": {"tracklist": [{"title": "All In My Head"}, {"title": "No Fun"}]},
        "24": {"tracklist": [{"title": "No Fun"}]},
        "25": {"tracklist": [{"title": "Can't Go Back"}]},
        "26": {"tracklist": [{"title": "Anthem Part Two"}, {"title": "Anthem"}]},
        "27": {"tracklist": [{"title": "Another Song"}]},
    }

    def _status(self, title):
        return _tracklist_svc(self._DETAILS)._scan_releases(
            title, self._CATALOGUE, artist_verified=True
        )

    def test_the_six_real_singles_are_detected(self):
        for title in (
            "Edging", "One More Time", "More Than You Know",
            "All In My Head", "No Fun", "Can't Go Back",
        ):
            status = self._status(title)
            assert status is not None, f"{title!r} is a real Discogs single"
            assert status["is_single"] is True

    def test_the_deep_cuts_are_not_singles(self):
        for title in (
            "Anthem Part 3", "Dance With Me", "Fell in Love", "Terrified",
            "Turpentine", "You Don't Know What You've Got", "Blink Wave",
            "When We Were Young", "Bad News", "Other Side", "Childhood",
            "Take Me In",
        ):
            assert self._status(title) is None, f"{title!r} must not be a single"


class TestHighConfidenceOnly:
    """Discogs confirms a single on a near-exact VERIFIED match (high band),
    or on an unverified global-search match in the MEDIUM band — the
    deliberate 2026-09-05 design (``DISCOGS_UNVERIFIED_WEIGHT`` caps
    unverified matches below the full-confidence band so they can never be
    definitive, but they still count as evidence)."""

    def test_exact_verified_match_confirms(self):
        result = calculate_discogs_confidence("Övergivenheten", 1.0, True)
        assert result["matched"] is True
        assert result["confidence"] >= 0.85

    def test_fuzzy_match_does_not_confirm(self):
        # "Dreams of Nowhere" vs the unrelated "Nerve" promo scored 0.75 —
        # well above the old 0.40 gate, so it confirmed. 0.85 × 0.75 = 0.64 is
        # below the verified minimum → never confirms a single.
        result = calculate_discogs_confidence("Dreams of Nowhere", 0.75, True)
        assert result["matched"] is False
        assert result["confidence"] < 0.85

    def test_unverified_match_confirms_only_in_the_medium_band(self):
        # An unverified (global-search) EXACT match counts as MEDIUM evidence:
        # 0.60 × 1.0 = 0.60 ≥ DISCOGS_MIN_UNVERIFIED_CONFIDENCE (0.50) →
        # matched, but strictly below DISCOGS_FULL_CONFIDENCE (0.85) so it
        # can never be treated as definitive or trigger the early exit. (The
        # old "never confirms" assertion here predates the 2026-09-05
        # medium-band design; reinstating it would also kill the revived
        # global-search fallback, which only ever runs unverified.)
        result = calculate_discogs_confidence("Some Track", 1.0, False)
        assert result["matched"] is True
        assert result["confidence"] < 0.85

    def test_unverified_fuzzy_match_does_not_confirm(self):
        # 0.60 × 0.75 = 0.45 < the unverified minimum → no evidence at all.
        result = calculate_discogs_confidence("Some Track", 0.75, False)
        assert result["matched"] is False
