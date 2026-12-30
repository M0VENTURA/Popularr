"""Regression tests: MusicBrainz cover art + album metadata fixes.

Covers:
1. ``apply_mbid_to_album`` downloads cover art from Cover Art Archive and
   embeds it into every track file (the reported "MB lookup doesn't update
   cover art").
2. ``fetch_album_art_from_musicbrainz`` prefers a CONCRETE release's CAA art
   (per-release art is more populated than release-group art).
3. The MB search's artist-only fallback keeps ALBUM relevance via fuzzy
   title similarity (the reported "only artist used for results").
4. ``fetch_musicbrainz_release_metadata`` captures the full MB checklist:
   composer / lyricist / iswc / original_title / absolute_track_number /
   compilation / original_date / album_artist_mbid.
"""

from __future__ import annotations


class TestAlbumArtAppliedToEveryTrack:
    def test_cover_bytes_embedded_into_every_file(self, monkeypatch, tmp_path):
        """The reported "MB lookup doesn't update cover art".

        RE-BASELINED: ``album_service.apply_mbid_to_album`` /
        ``update_file_tags`` no longer exist. The embed lives in
        ``services.enrichment.album_art_service.apply_album_art_to_tracks``
        (which resolves every file of the album and writes the picture into
        each); the id fan-out across an album's rows lives in
        ``album_service.update_album_ids``. This drives the EMBED function with
        fakes — the intent is unchanged: the cover bytes reach EVERY file.
        """
        import contextlib

        from services.enrichment import album_art_service as aas
        from services.metadata import tag_file_service as tfs

        fake_cover = b"\xff\xd8fakejpegdata"
        files = [tmp_path / "s1.mp3", tmp_path / "s2.mp3"]
        for f in files:
            f.write_bytes(b"fake-audio-bytes")

        class _Row:
            """Mirrors a SQLAlchemy row: ``_mapping`` plus tuple indexing."""

            def __init__(self, row_id, file_path):
                self._mapping = {"id": row_id, "file_path": file_path}
                self._tuple = (row_id, file_path)

            def __len__(self):
                return 2

            def __getitem__(self, index):
                return self._tuple[index]

        class _Result:
            def fetchall(self):
                return [
                    _Row(str(i), str(f)) for i, f in enumerate(files, start=1)
                ]

        class _FakeSession:
            def execute(self, *a, **k):
                return _Result()

        @contextlib.contextmanager
        def _fake_db_session(*a, **k):
            yield _FakeSession()

        monkeypatch.setattr(aas, "db_session", _fake_db_session)
        # ``tag_file_service`` is imported LAZILY inside the function, so the
        # fakes are patched on that module, not on album_art_service.
        monkeypatch.setattr(tfs, "resolve_music_file_path", lambda p: p)
        import helpers.config_helpers as ch

        monkeypatch.setattr(
            ch,
            "get_metadata_update_config",
            lambda: {"update_on_files": {"cover_art": True}},
        )

        written = []

        def _fake_write_tags_to_file(path, tags):
            written.append((path, tags))
            return True

        monkeypatch.setattr(tfs, "write_tags_to_file", _fake_write_tags_to_file)

        applied = aas.apply_album_art_to_tracks(
            "Artist", "Album", fake_cover, "image/jpeg"
        )

        assert applied == 2
        assert {p for p, _tags in written} == {str(f) for f in files}, (
            "the cover must be written to EVERY file of the album"
        )
        for _path, tags in written:
            assert tags.get("cover_art_data") == fake_cover
            assert tags.get("cover_art_mime") == "image/jpeg"

    def test_a_run_without_album_art_writes_nothing(self, monkeypatch):
        """No bytes → nothing to embed, and no DB work at all."""
        from services.enrichment import album_art_service as aas

        called = []
        monkeypatch.setattr(
            aas, "db_session", lambda *a, **k: called.append("db")
        )
        assert aas.apply_album_art_to_tracks("Artist", "Album", b"") == 0
        assert called == []


class TestFetchMusicbrainzReleaseMetadataChecklist:
    def test_captures_full_mb_checklist(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mbs

        release = {
            "id": "rel-1",
            "title": "Utopie",
            "date": "2025-05-16",
            "artist-credit": [{"name": "Aephanemer", "artist": {"id": "art-1", "name": "Aephanemer"}}],
            "release-group": {
                "id": "rg-1",
                "first-release-date": "2025-05-16",
                "primary-type": "Album",
                "secondary-types": [],
            },
            "media": [
                {
                    "position": 1,
                    "tracks": [
                        {
                            "position": 1,
                            "title": "La rivière souterraine",
                            "length": 240000,
                            "recording": {
                                "id": "rec-1",
                                "title": "La rivière souterraine",
                                "artist-credit": [{"name": "Aephanemer"}],
                                "relations": [
                                    {
                                        "type": "performance",
                                        "work": {
                                            "id": "work-1",
                                            "title": "La rivière souterraine",
                                            "iswc": "T-123.456.789-0",
                                            "artist-credit": [{"name": "Aephanemer"}],
                                            "relations": [
                                                {"type": "composer", "artist": {"name": "M. Goyat"}},
                                                {"type": "lyricist", "artist": {"name": "M. Goyat"}},
                                            ],
                                        },
                                    }
                                ],
                                "genres": [{"name": "Melodic Death Metal"}],
                            },
                        }
                    ],
                },
                {
                    "position": 2,
                    "tracks": [
                        {
                            "position": 1,
                            "title": "Contrepoint",
                            "length": 250000,
                            "recording": {
                                "id": "rec-2",
                                "title": "Contrepoint",
                                "artist-credit": [{"name": "Aephanemer"}],
                            },
                        }
                    ],
                },
            ],
        }

        monkeypatch.setattr(mbs, "get_shared_mb_client", lambda: _FakeMbClient(release))

        meta = mbs.fetch_musicbrainz_release_metadata("rel-1")
        assert meta is not None
        assert meta["release_mbid"] == "rel-1"
        assert meta["release_group_mbid"] == "rg-1"
        assert meta["album_artist_mbid"] == "art-1"
        assert meta["compilation"] == 0
        assert meta["original_date"] == "2025-05-16"
        assert meta["original_year"] == "2025"
        assert meta["disc_count"] == 2

        tracks = meta["tracks"]
        assert len(tracks) == 2
        t1, t2 = tracks[0], tracks[1]
        # Medium-specific track number + absolute sequential number.
        assert t1["track_number"] == 1
        assert t1["absolute_track_number"] == 1
        assert t2["track_number"] == 1
        assert t2["absolute_track_number"] == 2
        assert t1["disc_number"] == 1
        assert t2["disc_number"] == 2
        # Composer / lyricist / iswc / work MBID.
        assert t1["composer"] == "M. Goyat"
        assert t1["lyricist"] == "M. Goyat"
        assert t1["iswc"] == "T-123.456.789-0"
        assert t1["work_mbid"] == "work-1"
        assert t1["musicbrainz_genres"] == "Melodic Death Metal"


class _FakeMbClient:
    def __init__(self, release):
        self.release = release

    def get_release(self, release_id, inc=""):
        return self.release


class TestMbSearchAlbumRelevanceFallback:
    async def test_artist_fallback_keeps_album_relevance(self, monkeypatch, client):
        """When the strict artist+album query returns 0 groups, the
        artist-only fallback must filter by fuzzy album-title similarity so
        the user doesn't see ALL the artist's releases (the reported "only
        artist used" bug).

        Driven through the app's test ``client``: the Quart route reads the
        request through the framework's context locals, so a monkeypatched
        module-level ``request`` raises "Not within an app context".
        """
        from routes import musicbrainz_routes as mb_routes

        groups = [
            {"id": "rg-1", "title": "Utopie", "artist-credit": [{"name": "Aephanemer"}], "first-release-date": "2025-05-16", "primary-type": "Album"},
            {"id": "rg-2", "title": "Prokopton", "artist-credit": [{"name": "Aephanemer"}], "first-release-date": "2019-01-01", "primary-type": "Album"},
            {"id": "rg-3", "title": "Emotional Wounds", "artist-credit": [{"name": "Aephanemer"}], "first-release-date": "2021-01-01", "primary-type": "Album"},
        ]

        class _FakeClient:
            def get(self, endpoint, **kwargs):
                # First call = strict artist+album (returns empty), the
                # releasegroup fallback also returns empty, then the
                # artist-only fallback returns the whole catalogue.
                query = kwargs["params"]["query"]
                if "releasegroup" in query:
                    return {"release-groups": []}
                return {"release-groups": groups}

        monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: _FakeClient())

        resp = await client.post(
            "/api/musicbrainz/search",
            json={"artist": "Aephanemer", "album": "Utopie"},
        )
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["success"] is True
        titles = [r["title"] for r in data["releases"]]
        assert "Utopie" in titles
        # The unrelated artist releases are filtered OUT by fuzzy similarity.
        assert "Emotional Wounds" not in titles
