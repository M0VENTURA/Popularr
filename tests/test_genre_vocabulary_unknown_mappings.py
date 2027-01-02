"""CSV review: two unknown provider values got a mapping, three deliberately not.

From the collection report:

* ``Conscious`` (Discogs, 122 rows — Eminem, Kneecap, Everlast, Ice Cube) is
  Discogs's conscious-hip-hop style → ``conscious_hip_hop``.
* ``Score`` (Discogs 111 / LB 43 / MB 39 — Brian Tyler, Epica, Danny Elfman,
  Trent Reznor) is always a film/game score → ``film_score``.

Left unmapped on purpose:

* ``pop-metal`` (ListenBrainz: Kiss, Dio, Mötley Crüe — hard rock / glam) and
  ``pop metal`` (MusicBrainz: Papa Roach, Bring Me the Horizon, Poppy, Battle
  Beast — alternative metal / metalcore) are two DIFFERENT populations; one
  alias cannot serve both.
* ``indie`` (Modest Mouse, Franz Ferdinand, Interpol — umbrella over indie
  rock and indie pop).
* ``am pop`` (Beatles, Abba, Elvis — a 60s radio format, not a genre).
"""

from __future__ import annotations

from services.enrichment.genre_vocabulary import get_vocabulary


class TestMappedValues:
    def test_conscious_maps_to_conscious_hip_hop(self):
        result = get_vocabulary().classify("Conscious")
        assert result.kind == "genre"
        assert result.canonical == "conscious_hip_hop"

    def test_score_maps_to_film_score(self):
        result = get_vocabulary().classify("Score")
        assert result.kind == "genre"
        assert result.canonical == "film_score"

    def test_the_existing_spellings_still_resolve(self):
        vocab = get_vocabulary()
        assert vocab.classify("conscious hip hop").canonical == "conscious_hip_hop"
        assert vocab.classify("original score").canonical == "film_score"


class TestDeliberatelyUnmapped:
    def test_pop_metal_stays_unknown_in_both_spellings(self):
        vocab = get_vocabulary()
        for token in ("pop metal", "pop-metal"):
            assert vocab.classify(token).kind == "unknown"

    def test_indie_and_am_pop_stay_unknown(self):
        vocab = get_vocabulary()
        for token in ("indie", "am pop"):
            assert vocab.classify(token).kind == "unknown"
