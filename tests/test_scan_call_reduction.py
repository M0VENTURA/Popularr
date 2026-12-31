"""Two requests saved per scan: fail-fast MusicBrainz transport and a deferred
writer pass.

1. MusicBrainz answers overload with 503. The shared session retried those three
   times, so one logical call was four HTTP attempts and four read timeouts
   before the circuit breaker could react. The client then used a one-retry
   session; that still spent a second rate-limited slot on every 503 (1.5 slots
   per lookup at the measured ~50 % 503 rate), so the default is now a
   SINGLE-ATTEMPT session — the breaker (shared + escalating), the recent-failure
   memo, the queue dispatcher and the scan's wait-then-retry own the retry.

2. The cover detector resolved every track's writers BEFORE the work-first step.
   That step often settles a track from its stored work MBID without consulting
   a writer at all, so the resolution (a DB read, and for a row without one a
   recording search plus a ``get_recording`` fetch) was wasted. The writer pass
   now builds after the work/ISRC/relation steps and only sees the tracks they
   did not settle.
"""

from __future__ import annotations


# ---------------------------------------------------------------------------
# 1. MusicBrainz uses a single-attempt session
# ---------------------------------------------------------------------------


def test_musicbrainz_default_session_is_single_attempt() -> None:
    from api_clients import session, timeout_safe_session
    from api_clients.musicbrainz_http import MusicBrainzHttpClient

    client = MusicBrainzHttpClient(enabled=True)

    assert client.session is not session, (
        "MusicBrainz is back on the three-retry shared session — every 503 "
        "costs four requests and four read timeouts again"
    )
    assert client.session is not timeout_safe_session, (
        "the one-retry session spends a second rate-limited slot on every 503; "
        "the breaker / queue / scan retry now owns that retry"
    )
    assert getattr(client.session._transport, "_retries", None) == 0, (
        "the MusicBrainz transport must make exactly one HTTP attempt per call"
    )
    # A caller-supplied session (tests, tooling) still wins.
    assert MusicBrainzHttpClient(http_session=session).session is session


# ---------------------------------------------------------------------------
# 2. The writer pass runs after the work step
# ---------------------------------------------------------------------------


class _EmptyMB:
    def browse_work_recordings(self, *a, **k):
        return []

    def lookup_by_isrc(self, *a, **k):
        return []

    def lookup_recording_metadata(self, *a, **k):
        return {}

    def get_recording_relations(self, *a, **k):
        return []

    def search_recordings(self, *a, **k):
        return []

    def get_release(self, *a, **k):
        return {}

    def search_releases(self, *a, **k):
        return []


def _run(monkeypatch):
    import services.enrichment.cover_detector_impl as impl

    det = impl.CoverDetector(db_connection=None)
    det.mb = _EmptyMB()

    # Track 1 is settled by the WORK step: a stored work MBID whose title
    # matches, and a work lookup that resolves an original by another artist.
    monkeypatch.setattr(det, "_work_title_matches_track", lambda *a, **k: True)
    monkeypatch.setattr(
        det,
        "_detect_via_work_id",
        lambda **k: {"artist": "Original Artist", "year": 1990, "confidence": "high"},
    )

    # Track 2 stays unresolved, so it would have been the only track needing a
    # writer. Capture the settled set the writer pass is handed.
    seen_at_writer_pass: list[set[str]] = []

    def _collect_writers(tracks, album_artist, seen_track_ids=None):
        seen_at_writer_pass.append(set(seen_track_ids or set()))
        return {}

    monkeypatch.setattr(det, "_collect_track_writers", _collect_writers)
    monkeypatch.setattr(det, "_resolve_album_release_mbid", lambda *a, **k: "")
    monkeypatch.setattr(det, "_clear_unconfirmed_verdicts", lambda *a, **k: None)
    monkeypatch.setattr(det, "_persist_checked", lambda *a, **k: None)
    monkeypatch.setattr(
        impl,
        "apply_cover_metadata_batch",
        lambda conn, updates: [u["track_id"] for u in updates],
    )

    tracks = [
        {
            "id": "t1",
            "title": "Song",
            "artist": "Cover Band",
            "work_mbid": "work-1",
            "recording_mbid": "rec-1",
        },
        {"id": "t2", "title": "Other", "artist": "Cover Band"},
    ]
    det.detect_covers_for_album("Album", "Cover Band", tracks)
    return seen_at_writer_pass


def test_the_writer_pass_only_sees_tracks_the_work_step_did_not_settle(monkeypatch) -> None:
    seen_at_writer_pass = _run(monkeypatch)

    assert seen_at_writer_pass, "the writer pass did not run"
    assert "t1" in seen_at_writer_pass[0], (
        "the writer pass ran before the work step — t1 was settled without a "
        "writer and its resolution was wasted"
    )
    assert "t2" not in seen_at_writer_pass[0]


# ---------------------------------------------------------------------------
# 4. Title variants share one search
# ---------------------------------------------------------------------------


def test_title_variants_are_or_ed_into_one_search() -> None:
    import services.enrichment.cover_detector_impl as impl

    det = impl.CoverDetector(db_connection=None)
    queries: list[str] = []

    class _MB:
        def search_recordings(self, query, limit=10):
            queries.append(query)
            return []

    det.mb = _MB()
    det._search_recordings_by_title("Song (Live)", limit=10, artist="Artist")

    # The annotated and stripped titles share the constrained query, and only
    # the unconstrained fallback is a second request.
    assert len(queries) == 2, (
        "each title variant became its own search — a miss costs 2 variants x "
        "2 artist modes = 4 rate-limited requests"
    )
    assert " OR " in queries[0]
    assert 'artist:"Artist"' in queries[0]


def test_title_variants_without_artist_are_one_search() -> None:
    import services.enrichment.cover_detector_impl as impl

    det = impl.CoverDetector(db_connection=None)
    queries: list[str] = []

    class _MB:
        def search_recordings(self, query, limit=10):
            queries.append(query)
            return []

    det.mb = _MB()
    det._search_recordings_by_title("Song (Live)", limit=10)

    assert len(queries) == 1, queries
    assert " OR " in queries[0]


# ---------------------------------------------------------------------------
# 2. The recording search page is capped, the cache key is not
# ---------------------------------------------------------------------------


def test_the_recording_search_page_is_capped_without_invalidating_the_cache() -> None:
    from services.enrichment.musicbrainz_service import MusicBrainzService

    limits: list[int] = []
    calls: list[str] = []

    class _Http:
        def search_recordings(self, query, limit=10, inc=""):
            limits.append(limit)
            calls.append(query)
            return [{
                "id": "rec-1",
                "title": "Song",
                "score": 100,
                "artist-credit": [{"name": "Artist", "artist": {"id": "a-1"}}],
                "releases": [],
                "relations": [],
            }]

    svc = MusicBrainzService(http_client=_Http(), enabled=True)
    svc._mbid_cache.clear()

    svc.get_suggested_mbid("Song", "Artist")
    svc.get_suggested_mbid("Song", "Artist")

    assert limits == [10], (
        "the search still requests the full 15-result payload for every track"
    )
    assert len(calls) == 1, (
        "capping the page invalidated the persisted MBID cache — the same "
        "track was searched twice"
    )


# ---------------------------------------------------------------------------
# 5. Mixed stored album types with a bound release do not re-search
# ---------------------------------------------------------------------------


def _album_with_types(types: list[str], titles: list[str] | None = None):
    titles = titles or [f"Song {i}" for i in range(len(types))]
    return [
        {
            "id": str(i + 1),
            "title": title,
            "musicbrainz_albumtype": value,
            "musicbrainz_releasegroupid": "rg-1",
        }
        for i, (value, title) in enumerate(zip(types, titles))
    ]


def test_mixed_album_types_with_a_bound_release_do_not_research(monkeypatch) -> None:
    from services.popularity.stages import album_stage

    searches: list[tuple] = []
    monkeypatch.setattr(
        album_stage,
        "_resolve_album_type",
        lambda *a, **k: searches.append(a) or ("album", None, None, None),
    )

    tracks = _album_with_types(["album", "album", "album+compilation"])
    result = album_stage.ensure_album_type(
        {"artist": "Artist", "album": "Album", "tracks": tracks}
    )

    assert result == "album"
    assert searches == [], (
        "a single stale tag row sent the album back through the release-group "
        "search even though it already carries a release-group MBID"
    )


def test_case_only_album_type_differences_do_not_research(monkeypatch) -> None:
    from services.popularity.stages import album_stage

    searches: list[tuple] = []
    monkeypatch.setattr(
        album_stage,
        "_resolve_album_type",
        lambda *a, **k: searches.append(a) or ("album", None, None, None),
    )

    tracks = _album_with_types(["Album", "album"])
    assert album_stage.ensure_album_type(
        {"artist": "Artist", "album": "Album", "tracks": tracks}
    ) in {"Album", "album"}
    assert searches == [], "capitalisation alone must not trigger a search"


def test_a_genuine_type_tie_still_researches(monkeypatch) -> None:
    """CONTROL: a 2-2 split has no majority, so the release is re-resolved."""
    from services.popularity.stages import album_stage

    searches: list[tuple] = []
    monkeypatch.setattr(
        album_stage,
        "_resolve_album_type",
        lambda *a, **k: searches.append(a) or ("album", None, None, None),
    )
    monkeypatch.setattr(
        album_stage, "_persist_album_type_to_tracks", lambda *a, **k: None
    )

    tracks = _album_with_types(["album", "album", "album+compilation", "album+compilation"])
    assert album_stage.ensure_album_type(
        {"artist": "Artist", "album": "Album", "tracks": tracks}
    ) == "album"
    assert searches, "a tie must still resolve against MusicBrainz"


# ---------------------------------------------------------------------------
# 3. The album release already holds each recording's relations
# ---------------------------------------------------------------------------


def test_the_snapshot_keeps_the_raw_recording_objects() -> None:
    from services.enrichment.album_release_snapshot import _snapshot_from_release

    release = {
        "id": "rel-1",
        "title": "Album",
        "release-group": {"id": "rg-1"},
        "media": [{
            "position": 1,
            "tracks": [{
                "id": "rt-1",
                "position": 1,
                "title": "Song",
                "recording": {
                    "id": "rec-1",
                    "title": "Song",
                    "relations": [
                        {"type": "performance", "target-type": "work",
                         "work": {"id": "work-1"}}
                    ],
                },
            }],
        }],
    }

    snapshot = _snapshot_from_release(release, "Album", [])

    detail = snapshot.recording_details.get("rec-1")
    assert detail is not None, "the release's recording objects were discarded"
    assert detail["relations"], "the relations the cover pass needs were dropped"


def test_a_recording_detail_with_relations_avoids_a_fetch(monkeypatch) -> None:
    import services.enrichment.cover_detector_impl as impl

    det = impl.CoverDetector(db_connection=None)
    fetched: list[str] = []
    monkeypatch.setattr(
        det, "_get_recording", lambda mbid, inc: fetched.append(mbid) or {}
    )
    monkeypatch.setattr(det, "_detect_via_work_id", lambda **k: {})

    det._detect_via_recording_relation(
        recording_mbid="rec-1",
        title="Song",
        performer="Cover Band",
        seed_recording={
            "id": "rec-1",
            "title": "Song",
            "relations": [
                {"type": "performance", "target-type": "work",
                 "work": {"id": "work-1"}}
            ],
        },
    )

    assert fetched == [], (
        "the relations step re-fetched a recording the album release already "
        "returned"
    )


def test_a_detail_without_relations_still_fetches(monkeypatch) -> None:
    """CONTROL: an empty relations list is not proof of 'no cover'."""
    import services.enrichment.cover_detector_impl as impl

    det = impl.CoverDetector(db_connection=None)
    fetched: list[str] = []
    monkeypatch.setattr(
        det, "_get_recording", lambda mbid, inc: fetched.append(mbid) or {}
    )

    det._detect_via_recording_relation(
        recording_mbid="rec-1",
        title="Song",
        performer="Cover Band",
        seed_recording={"id": "rec-1", "title": "Song", "relations": []},
    )

    assert fetched == ["rec-1"], (
        "a detail without relations must fall back to a real fetch"
    )


def test_the_scan_runner_forwards_the_album_recording_details(monkeypatch) -> None:
    from services.popularity import scan_stage_runner as runner

    captured: dict = {}

    def _fake_detect(album, artist, tracks, conn=None, force=False,
                     recording_details=None):
        captured["details"] = recording_details
        return []

    monkeypatch.setattr(runner, "detect_covers_for_album", _fake_detect)
    monkeypatch.setattr(
        runner, "get_feature", lambda *a, **k: True
    )
    runner._run_album_cover_detection(
        artist="Artist",
        album="Album",
        tracks=[{"id": "t1", "title": "Song", "artist": "Artist"}],
        options={"album_recording_details": {"rec-1": {"id": "rec-1"}}},
    )

    assert captured["details"] == {"rec-1": {"id": "rec-1"}}
