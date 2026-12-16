"""Foreground page work takes precedence over background MusicBrainz traffic."""

from __future__ import annotations

import threading
import time

import httpx

import api_clients.musicbrainz_http as mb
from services.catalogue_mutation_lock import catalogue_mutation_lock
from services.foreground_priority import foreground_mode
from services.metadata import album_tag_sync_service as tag_sync
from services.metadata import tag_file_service as tag_file


def _response(url: str, payload: dict) -> httpx.Response:
    request = httpx.Request("GET", url)
    return httpx.Response(200, json=payload, headers={"etag": ""}, request=request)


def _reset(monkeypatch):
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
    monkeypatch.setattr(mb, "_FG_WAITING", 0)
    monkeypatch.setattr(mb, "_FG_ACTIVE", 0)
    monkeypatch.setattr(mb, "_BG_INFLIGHT", 0)
    mb._ETAG_CACHE.clear()


def test_foreground_request_probes_through_an_open_background_breaker(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)

    class _Session:
        def get(self, url, **_kwargs):
            return _response(url, {"ok": True})

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    with foreground_mode(True):
        payload = client.get("release/foreground-probe")

    assert payload == {"ok": True}
    assert mb._CIRCUIT_OPEN_UNTIL == 0.0


def test_background_request_waits_while_foreground_is_active(monkeypatch):
    _reset(monkeypatch)
    fg_started = threading.Event()
    fg_release = threading.Event()
    bg_called = threading.Event()

    class _Session:
        def get(self, url, **_kwargs):
            if "foreground" in url:
                fg_started.set()
                fg_release.wait(5)
            else:
                bg_called.set()
            return _response(url, {"ok": True})

    client = mb.MusicBrainzHttpClient(http_session=_Session())

    def _fg():
        with foreground_mode(True):
            client.get("release/foreground")

    def _bg():
        client.get("release/background")

    fg = threading.Thread(target=_fg)
    bg = threading.Thread(target=_bg)
    fg.start()
    assert fg_started.wait(2)
    bg.start()
    time.sleep(0.15)
    assert not bg_called.is_set(), "background request started while foreground was active"
    fg_release.set()
    fg.join(2)
    bg.join(2)
    assert bg_called.is_set()


def test_foreground_request_waits_for_an_in_flight_background_request(monkeypatch):
    _reset(monkeypatch)
    bg_started = threading.Event()
    bg_release = threading.Event()
    fg_called = threading.Event()

    class _Session:
        def get(self, url, **_kwargs):
            if "background" in url:
                bg_started.set()
                bg_release.wait(5)
            else:
                fg_called.set()
            return _response(url, {"ok": True})

    client = mb.MusicBrainzHttpClient(http_session=_Session())

    def _bg():
        client.get("release/background")

    bg = threading.Thread(target=_bg)
    bg.start()
    assert bg_started.wait(2)

    def _fg():
        with foreground_mode(True):
            client.get("release/foreground")

    fg = threading.Thread(target=_fg)
    fg.start()
    time.sleep(0.15)
    assert not fg_called.is_set(), "foreground overlapped an in-flight background request"
    bg_release.set()
    bg.join(2)
    fg.join(2)
    assert fg_called.is_set()


def test_foreground_mutation_beats_queued_background_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    order: list[str] = []
    first_hold = threading.Event()
    release_first = threading.Event()

    def _bg1():
        with catalogue_mutation_lock("bg1"):
            order.append("bg1")
            first_hold.set()
            release_first.wait(5)

    def _bg2():
        with catalogue_mutation_lock("bg2"):
            order.append("bg2")

    def _fg():
        with foreground_mode(True):
            with catalogue_mutation_lock("fg"):
                order.append("fg")

    t1 = threading.Thread(target=_bg1)
    t1.start()
    assert first_hold.wait(2)
    fg = threading.Thread(target=_fg)
    fg.start()
    time.sleep(0.1)
    t2 = threading.Thread(target=_bg2)
    t2.start()
    time.sleep(0.1)
    release_first.set()
    fg.join(3)
    t2.join(3)
    t1.join(3)
    assert order == ["bg1", "fg", "bg2"]


def test_mp3_writer_accepts_album_release_tags():
    assert "releasedate" in tag_file._EXTENDED_ALBUM_TAG_FIELDS
    assert "albumversion" in tag_file._EXTENDED_ALBUM_TAG_FIELDS


def test_multivalue_album_dates_are_normalised():
    assert tag_sync._album_date_value("0001 \u2022 1999") == "1999"
    assert tag_sync._album_date_value("1999-01-01") == "1999-01-01"
    assert tag_sync._album_date_value("") == ""
