"""Two silent ListenBrainz request bugs.

1. Love sync re-sent a feedback POST for EVERY starred track on every run — an
   unbatched 1 req/s loop even when nothing changed. Only a newly starred track
   needs pushing.
2. The playlist generator passed the configured token as the client's
   ``http_session`` positional argument, so every request called ``.get`` on a
   string and raised, was swallowed, and the ListenBrainz playlist source
   silently contributed nothing.
"""

from __future__ import annotations

from contextlib import contextmanager

from services import love_sync_service as lss


class _Session:
    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass


@contextmanager
def _fake_db():
    yield _Session()


def test_only_newly_starred_tracks_are_pushed(monkeypatch):
    pushed: list[str] = []

    monkeypatch.setattr(lss, "db_session", _fake_db)
    monkeypatch.setattr(lss, "ensure_user_loved_tracks_table", lambda _s: None)
    monkeypatch.setattr(lss, "get_navidrome_users", lambda _s: [{"id": 1, "name": "u"}])
    monkeypatch.setattr(lss, "get_loved_track_ids", lambda _s, _uid: ["old"])
    monkeypatch.setattr(lss, "unstar_all_for_user", lambda _s, _uid: None)
    monkeypatch.setattr(lss, "upsert_loved_track", lambda _s, _uid, _tid: None)
    monkeypatch.setattr(lss, "_get_listenbrainz_token", lambda _s, _uid: "tok")
    monkeypatch.setattr(
        lss, "_push_love_to_listenbrainz",
        lambda _s, _token, track_id: pushed.append(track_id),
    )

    class _Navidrome:
        def get_starred_items(self):
            return {"song": [{"id": "old"}, {"id": "new"}]}

    result = lss.sync_all_users(navidrome_client=_Navidrome())

    assert pushed == ["new"], (
        "a track loved before this run must not be POSTed again"
    )
    assert result["total_loved"] == 2


def test_the_generator_passes_the_token_as_the_user_token(monkeypatch):
    import api_clients.listenbrainz as lb
    from services.playlists import generator_service as gs

    captured: dict = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        def get_top_recordings_for_artist(self, _mbid):
            return [{"track_name": "Song", "artist_name": "Artist"}]

    monkeypatch.setattr(lb, "ListenBrainzClient", _FakeClient)
    monkeypatch.setattr(
        "helpers.config_helpers.get_config",
        lambda: {"api_integrations": {"listenbrainz": {"token": "tok"}}},
    )

    tracks = gs._collect_listenbrainz([{"artist": "Artist", "artist_mbid": "m-1"}])

    assert captured["args"] == (), (
        "the token must not be bound to http_session (the first positional arg)"
    )
    assert captured["kwargs"].get("user_token") == "tok"
    assert tracks and tracks[0]["title"] == "Song"
