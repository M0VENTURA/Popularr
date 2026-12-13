"""VA compilation genres must not fall back to the album/release-group.

The compilation's release group is the ALBUM, so using it painted every track
with the same genres. Only a recording's own genres count; a track with none
stays empty. The album-level Discogs lookup is skipped for the same reason (and
because its per-track-artist cache key made a large VA album issue one Discogs
search per track, stalling the track phase behind the 1 req/s limiter).
"""

from __future__ import annotations

from services.popularity.stages.track_stage import (
    _discogs_release_genres_allowed,
    _select_mb_genres,
    _single_detection_discogs_token,
)


def test_va_uses_only_the_recording_genres():
    calls: list[str] = []

    def recording():
        calls.append("recording")
        return [{"name": "punk"}]

    def release_group():
        calls.append("release-group")
        return [{"name": "compilation"}]

    result = _select_mb_genres(
        is_va_compilation=True,
        recording_genres=recording,
        release_group_genres=release_group,
    )

    assert result == [{"name": "punk"}]
    assert calls == ["recording"], "the VA branch touched the release group"


def test_va_with_no_recording_genres_stays_empty():
    calls: list[str] = []

    def recording():
        calls.append("recording")
        return []

    def release_group():
        calls.append("release-group")
        return [{"name": "compilation"}]

    result = _select_mb_genres(
        is_va_compilation=True,
        recording_genres=recording,
        release_group_genres=release_group,
    )

    assert result == []
    assert calls == ["recording"], "an empty recording fell back to the album"


def test_single_artist_album_prefers_release_group_without_a_recording_call():
    calls: list[str] = []

    def recording():
        calls.append("recording")
        return [{"name": "recording"}]

    def release_group():
        calls.append("release-group")
        return [{"name": "album"}]

    result = _select_mb_genres(
        is_va_compilation=False,
        recording_genres=recording,
        release_group_genres=release_group,
    )

    assert result == [{"name": "album"}]
    assert calls == ["release-group"]


def test_single_artist_album_falls_back_to_the_recording():
    calls: list[str] = []

    def recording():
        calls.append("recording")
        return [{"name": "recording"}]

    def release_group():
        calls.append("release-group")
        return []

    result = _select_mb_genres(
        is_va_compilation=False,
        recording_genres=recording,
        release_group_genres=release_group,
    )

    assert result == [{"name": "recording"}]
    assert calls == ["release-group", "recording"]


def test_discogs_album_genres_are_skipped_on_a_va_compilation():
    assert _discogs_release_genres_allowed({"is_va_compilation": True}) is False
    assert _discogs_release_genres_allowed({"is_va_compilation": False}) is True
    assert _discogs_release_genres_allowed(None) is True


def test_single_detection_skips_discogs_on_a_va_compilation():
    assert _single_detection_discogs_token({"is_va_compilation": True}, "token") == ""
    assert _single_detection_discogs_token({"is_va_compilation": False}, "token") == "token"
