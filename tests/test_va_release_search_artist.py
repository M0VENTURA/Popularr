"""Various Artists releases must be searched under the album's artist."""

from __future__ import annotations

from services.downloads.download_matching_service import resolve_release_artist


def test_va_compilation_searches_the_album_credit():
    artist, is_compilation = resolve_release_artist(
        "Some Performer", "Various Artists", album="Now That's What I Call Music"
    )
    assert artist == "Various Artists"
    assert is_compilation is True


def test_performer_on_a_va_album_keeps_the_album_credit():
    artist, is_compilation = resolve_release_artist(
        "The Killers", "Various Artists", album="Now 50"
    )
    assert artist == "Various Artists"
    assert is_compilation is True


def test_a_normal_album_searches_its_own_artist():
    artist, is_compilation = resolve_release_artist(
        "The Killers", "The Killers", album="Hot Fuss"
    )
    assert artist == "The Killers"
    assert is_compilation is False


def test_generic_track_credit_falls_back_to_album_artist():
    artist, _ = resolve_release_artist(
        "Various Artists", "Some Band", album="Album"
    )
    assert artist == "Some Band"
