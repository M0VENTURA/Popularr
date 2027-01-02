"""A subtitle belongs to a SELF-TITLED album only.

Reported: Alter Bridge — "One Day Remains" showed as
"One Day Remains (One Day Remains (Deluxe Edition))". The specific release
title was passed as a subtitle and appended to an album that already named
itself. The edition name is a tagline under the title, not part of it; only a
self-titled album (album title == artist — Weezer's "Blue Album") needs the
subtitle to tell its releases apart.
"""

from __future__ import annotations

import pytest

from helpers.album_titles import album_display_title


@pytest.fixture(autouse=True)
def _sqlite_regexp_replace():
    """The album page's ORDER BY uses the Postgres regexp_replace function."""
    import re as _re

    from conftest import register_sqlite_regexp_replace
    from db.engine import get_engine

    def _regexp_replace(value, pattern, repl, flags=""):
        if value is None:
            return None
        try:
            return _re.sub(
                pattern, repl, str(value),
                flags=_re.IGNORECASE if "i" in flags else 0,
            )
        except Exception:
            return str(value)

    engine = get_engine()
    register_sqlite_regexp_replace(engine)
    try:
        with engine.connect() as conn:
            pooled = conn.connection
            dbapi = getattr(pooled, "dbapi_connection", None) or pooled.driver_connection
            dbapi.create_function("regexp_replace", -1, _regexp_replace)
    except Exception:
        pass
    yield


class TestANonSelfTitledAlbumShowsItsOwnTitle:
    def test_the_album_page_title_is_the_album_name_only(self):
        assert (
            album_display_title(
                "One Day Remains",
                "",
                "",
                "One Day Remains (Deluxe Edition)",
                artist="Alter Bridge",
            )
            == "One Day Remains"
        )

    def test_the_release_title_never_nests_into_the_album_title(self):
        # Even a self-titled album whose release title repeats the album name
        # shows the edition marker once, not "Weezer (Weezer (Blue Album))".
        assert (
            album_display_title(
                "Weezer",
                "",
                "",
                "Weezer (Blue Album)",
                artist="Weezer",
            )
            == "Weezer (Blue Album)"
        )


class TestASelfTitledAlbumKeepsItsSubtitle:
    def test_disambiguation_still_shows_for_a_self_titled_album(self):
        assert (
            album_display_title("Weezer", "Blue Album", artist="Weezer")
            == "Weezer (Blue Album)"
        )

    def test_artist_matching_ignores_case(self):
        assert (
            album_display_title("Weezer", "Green Album", artist="weezer")
            == "Weezer (Green Album)"
        )


class TestASubtitleOnlyDisambiguates:
    def test_a_unique_title_drops_the_subtitle(self):
        # Backstreet Boys' only self-titled album: no second release with the
        # same title, so the subtitle has nothing to disambiguate.
        assert (
            album_display_title(
                "Backstreet Boys",
                "1997 US debut album compiling Backstreet Boys (1996) and Backstreet's Back (1997)",
                artist="Backstreet Boys",
                ambiguous=False,
            )
            == "Backstreet Boys"
        )

    def test_an_ambiguous_title_keeps_a_short_subtitle(self):
        assert (
            album_display_title(
                "Weezer", "Blue Album", artist="Weezer", ambiguous=True
            )
            == "Weezer (Blue Album)"
        )

    def test_a_sentence_like_disambiguation_is_never_a_subtitle(self):
        assert (
            album_display_title(
                "Backstreet Boys",
                "1997 US debut album compiling Backstreet Boys (1996) and Backstreet's Back (1997)",
                artist="Backstreet Boys",
            )
            == "Backstreet Boys"
        )


class TestTheOldCallersStillWork:
    def test_without_an_artist_the_subtitle_is_appended(self):
        assert album_display_title("Weezer", "Blue Album") == "Weezer (Blue Album)"

    def test_a_subtitle_equal_to_the_album_is_ignored(self):
        assert album_display_title("Weezer", "Weezer") == "Weezer"


class TestTheReportedAlterBridgeAlbumPage:
    async def test_the_album_page_title_is_the_album_name_only(self, client, db_session):
        from sqlalchemy import text
        from urllib.parse import quote

        db_session.execute(
            text(
                "INSERT INTO tracks (id, artist, album_artist, album, title, "
                "file_path, release_title, year) VALUES ('ab-one-day', 'Alter Bridge', "
                "'Alter Bridge', 'One Day Remains', 'Open Your Eyes', "
                "'/music/ab-one-day.flac', 'One Day Remains (Deluxe Edition)', '2004')"
            )
        )
        db_session.commit()

        resp = await client.get(
            f"/album/{quote('Alter Bridge')}/{quote('One Day Remains')}"
        )
        body = await resp.get_data(as_text=True)

        assert resp.status_code == 200
        assert "One Day Remains (One Day Remains (Deluxe Edition))" not in body
        assert "One Day Remains (Deluxe Edition)" in body, "the edition tagline stays"

