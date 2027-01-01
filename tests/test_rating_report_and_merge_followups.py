"""Follow-ups from the 2027-01-01 collection-report review.

1. ``unmapped_values_for_row`` now SPLITS provider values before classifying —
   the pipeline does — so compound Discogs strings the pipeline resolves
   ("alternative/indie rock", "Funk / Soul") and split leftovers ("& Country")
   are no longer reported, and the safe vocabulary aliases resolve the rest.
2. A NULL ``stars`` with a 0★ V2 result is written as 0 instead of staying
   NULL beside ``v2_final_stars = 0``.
3. Merging duplicate artist spellings registers the old names as Alternate
   Names of the canonical artist so identity matching survives the rename.
"""

from __future__ import annotations

from sqlalchemy import text

from services.popularity.rating_v2.engine import RatingV2Result


class TestUnmappedValuesAreSplitBeforeClassifying:
    def test_compound_provider_values_the_pipeline_resolves_are_not_unmapped(self):
        from services.enrichment.genre_finalise import unmapped_values_for_row

        row = {
            "discogs_genres": [
                "alternative/indie rock",
                "Funk / Soul",
                "& Country",
                "Folk, World, & Country",
                "rock/goth rock",
            ],
        }
        counts = unmapped_values_for_row(row)
        for resolved in (
            "alternative/indie rock", "Funk / Soul", "& Country",
            "Folk, World, & Country", "rock/goth rock",
        ):
            assert resolved not in counts, counts

    def test_a_genuinely_unknown_token_is_still_reported(self):
        from services.enrichment.genre_finalise import unmapped_values_for_row

        counts = unmapped_values_for_row({"discogs_genres": ["zzz mystery genre"]})
        assert counts == {"zzz mystery genre": 1}

    def test_the_new_vocabulary_aliases_resolve_the_known_gaps(self):
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
        for raw, expected in (
            ("psychedelic", "psychedelic_rock"),
            ("hairmetal", "glam_metal"),
            ("hip hop music", "hip_hop"),
            ("melodic heavy metal", "heavy_metal"),
            ("adult alternative rock", "alternative_rock"),
            ("general hard rock", "hard_rock"),
            ("rock roll", "rock_and_roll"),
            ("bubblegum punk", "pop_punk"),
        ):
            classification = vocab.classify(raw)
            assert classification.canonical == expected, (raw, classification)

    def test_indie_stays_unmapped_deliberately(self):
        """'indie' is excluded on purpose (v7 note / pinned requirement)."""
        from services.enrichment.genre_vocabulary import get_vocabulary, KIND_GENRE

        assert get_vocabulary().classify("indie").kind != KIND_GENRE


class TestNullStarsAreNormalisedOnApply:
    def test_a_null_star_row_with_a_zero_result_is_written(self, db_session):
        from services.popularity.rating_v2.service import apply_v2_stars

        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(
            text(
                "INSERT INTO tracks (id, artist, album, title, stars) "
                "VALUES ('t-null', 'A', 'B', 'S', NULL)"
            )
        )
        db_session.commit()

        stats = apply_v2_stars(
            [{"id": "t-null", "track_id": "t-null", "stars": None}],
            {"t-null": RatingV2Result(track_id="t-null", stars=0)},
            migration_id="v2-null-test",
        )
        assert stats["stars"] == 1
        db_session.expire_all()
        stars = db_session.execute(
            text("SELECT stars FROM tracks WHERE id = 't-null'")
        ).scalar()
        assert stars == 0


class TestMergeRegistersAlternateNames:
    async def test_a_merge_links_the_old_spellings_as_alternate_names(
        self, client, monkeypatch
    ):
        import routes.misc_routes as misc
        from services.metadata import artist_alias_service as alias_service

        monkeypatch.setattr(
            misc, "normalize_existing_artist_rows", lambda **kwargs: 3
        )
        from services.metadata import file_write_policy

        monkeypatch.setattr(
            file_write_policy, "filter_library_file_tags", lambda *a, **k: {}
        )
        calls: list[tuple[str, str]] = []

        def _add_alias(artist, alias):
            calls.append((artist, alias))
            return {"success": True, "aliases": [alias]}, 200

        monkeypatch.setattr(alias_service, "add_alias", _add_alias)

        resp = await client.post(
            "/api/duplicate-artists/merge",
            json={
                "new_artist": "Nick Cave & the Bad Seeds",
                "source_artists": ["Nick Cave & the Bad Seeds", "Nick Cave and the Bad Seeds"],
            },
        )
        body = await resp.get_json()
        assert resp.status_code == 200
        assert body["success"] is True
        assert body["aliases_added"] == ["Nick Cave and the Bad Seeds"]
        assert calls == [("Nick Cave & the Bad Seeds", "Nick Cave and the Bad Seeds")], (
            "only the real variant spelling is linked, not a case-variant of the canonical name"
        )

    async def test_a_dry_run_links_nothing(self, client, monkeypatch):
        import routes.misc_routes as misc
        from services.metadata import artist_alias_service as alias_service

        monkeypatch.setattr(
            misc, "normalize_existing_artist_rows", lambda **kwargs: 3
        )
        calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            alias_service, "add_alias",
            lambda artist, alias: (calls.append((artist, alias)) or {"success": True}, 200),
        )

        resp = await client.post(
            "/api/duplicate-artists/merge",
            json={
                "new_artist": "Canonical",
                "source_artists": ["Variant"],
                "dry_run": True,
            },
        )
        assert resp.status_code == 200
        assert calls == []
