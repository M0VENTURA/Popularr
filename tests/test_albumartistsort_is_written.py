"""``albumartistsort`` must actually be WRITTEN to an MP3.

REPORTED
--------
    albumartist:      Various Artists
    albumartistsort:  Franz Ferdinand
    path: .../Various Artists/2004 - Triple J's Hottest 100 (2004)/50. ... .mp3

``services.metadata.sort_names`` derived the right value ("Various Artists")
and ``_write_tags_to_file_impl`` handed it to the writer — but
``write_id3_tags`` fell through to the album-extended branch, and
``albumartistsort`` is not in ``_EXTENDED_ALBUM_TAG_FIELDS``. So it was SILENTLY
DROPPED and the file kept the track artist's sort name through every resave.

The ID3v2.4 sort frames (TSO2 album-artist, TSOP artist, TSOA album, TSOT title,
TSOC composer) had no writer branch at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _make_mp3(path: Path, *, tags: dict[str, str] | None = None) -> None:
    """A minimal but valid MP3 mutagen can open."""
    from mutagen.id3 import ID3, TALB, TIT2, TPE1, TPE2, TSO2, TSOP

    path.parent.mkdir(parents=True, exist_ok=True)
    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(413)
    path.write_bytes(frame * 20)

    id3 = ID3()
    values = dict(tags or {})
    id3.add(TIT2(encoding=3, text=[values.get("title", "The Dark of the Matinee")]))
    id3.add(TPE1(encoding=3, text=[values.get("artist", "Franz Ferdinand")]))
    id3.add(TPE2(encoding=3, text=[values.get("album_artist", "Various Artists")]))
    id3.add(TALB(encoding=3, text=["Triple J's Hottest 100 (2004)"]))
    if values.get("albumartistsort"):
        id3.add(TSO2(encoding=3, text=[values["albumartistsort"]]))
    if values.get("artistsort"):
        id3.add(TSOP(encoding=3, text=[values["artistsort"]]))
    id3.save(str(path))


def _read_sort(path: Path, frame: str) -> str:
    from mutagen.id3 import ID3

    tags = ID3(str(path))
    frames = tags.getall(frame)
    if not frames:
        return ""
    text = getattr(frames[0], "text", None) or []
    return str(text[0]).strip() if text else ""


class TestTheFrameIsWritten:
    def test_albumartistsort_reaches_TSO2(self, tmp_path):
        """⭐ THE REPRODUCTION."""
        from services.metadata.tag_file_service import write_id3_tags

        path = tmp_path / "track.mp3"
        _make_mp3(path, tags={"albumartistsort": "Franz Ferdinand"})

        ok = write_id3_tags(str(path), {"albumartistsort": "Various Artists"})

        assert ok is True
        assert _read_sort(path, "TSO2") == "Various Artists"

    def test_the_other_sort_frames_are_written_too(self, tmp_path):
        from services.metadata.tag_file_service import write_id3_tags

        path = tmp_path / "track.mp3"
        _make_mp3(path)
        write_id3_tags(
            str(path),
            {
                "artistsort": "Ferdinand, Franz",
                "albumsort": "Hottest 100, Triple J's",
                "titlesort": "Dark of the Matinee, The",
                "composersort": "Kapranos, Alex",
            },
        )
        assert _read_sort(path, "TSOP") == "Ferdinand, Franz"
        assert _read_sort(path, "TSOA") == "Hottest 100, Triple J's"
        assert _read_sort(path, "TSOT") == "Dark of the Matinee, The"
        assert _read_sort(path, "TSOC") == "Kapranos, Alex"

    def test_a_TXXX_spelling_is_removed(self, tmp_path):
        """A previous writer may have used TXXX:ALBUMARTISTSORT — clearing only
        the real frame would leave that value readable."""
        from mutagen.id3 import ID3, TXXX

        from services.metadata.tag_file_service import write_id3_tags

        path = tmp_path / "track.mp3"
        _make_mp3(path)
        tags = ID3(str(path))
        tags.add(TXXX(encoding=3, desc="ALBUMARTISTSORT", text=["Franz Ferdinand"]))
        tags.save(str(path))

        write_id3_tags(str(path), {"albumartistsort": "Various Artists"})

        tags = ID3(str(path))
        assert not tags.getall("TXXX:ALBUMARTISTSORT")
        assert _read_sort(path, "TSO2") == "Various Artists"

    def test_an_empty_value_clears_the_frame(self, tmp_path):
        from services.metadata.tag_file_service import write_id3_tags

        path = tmp_path / "track.mp3"
        _make_mp3(path, tags={"albumartistsort": "Franz Ferdinand"})

        write_id3_tags(str(path), {"albumartistsort": ""})

        assert _read_sort(path, "TSO2") == ""


class TestTheDerivationStillGatesIt:
    """The writer fix is only half: the value must still be derived only when
    the stored one is provably wrong."""

    def test_the_reported_contamination_is_corrected(self):
        from services.metadata.sort_names import sort_name_for_album_artist

        got = sort_name_for_album_artist(
            "Various Artists",
            existing_sort="Franz Ferdinand",
            track_artist="Franz Ferdinand",
        )
        assert got == "Various Artists"

    def test_a_correct_sort_is_left_alone(self):
        from services.metadata.sort_names import sort_name_for_album_artist

        assert (
            sort_name_for_album_artist(
                "The Beatles",
                existing_sort="Beatles, The",
                track_artist="The Beatles",
            )
            == ""
        )


class TestTheSavePathDerivesIt:
    def test_an_album_save_that_omits_artist_still_corrects_the_sort(self, tmp_path):
        """⭐ THE REPORTED PATH. Album saves carry only the fields being edited,
        so ``artist`` is often absent from the payload. The writer must read it
        from the FILE, or the contamination check can never fire."""
        from services.metadata.tag_file_service import _write_tags_to_file_impl

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Franz Ferdinand"},
        )

        # Album-level payload ONLY — no ``artist`` key.
        _write_tags_to_file_impl(
            str(path),
            {"album_artist": "Various Artists", "album": "Triple J's Hottest 100 (2004)"},
        )

        assert _read_sort(path, "TSO2") == "Various Artists", (
            "the sort name was not corrected on an album save without `artist`"
        )

    def test_an_already_correct_sort_is_not_churned(self, tmp_path):
        """A correct sort name must stay correct — the derivation returns "" and
        nothing overwrites it.

        (The FILE is still rewritten when the payload carries other fields, and
        the writer saves ID3v2.3, so byte equality is not the right assertion.)
        """
        from services.metadata.tag_file_service import _write_tags_to_file_impl

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Various Artists"},
        )

        _write_tags_to_file_impl(str(path), {"album_artist": "Various Artists"})

        assert _read_sort(path, "TSO2") == "Various Artists"


class TestItIsReadFromTheFileWhenThePayloadIsSilent:
    def test_the_artist_comes_from_the_file(self, tmp_path):
        from services.metadata.sort_names import read_existing_sort_and_artist

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Franz Ferdinand"},
        )

        sort_value, artist = read_existing_sort_and_artist(str(path))
        assert sort_value == "Franz Ferdinand"
        assert artist == "Franz Ferdinand"

    def test_an_unreadable_file_returns_empty_not_raises(self, tmp_path):
        from services.metadata.sort_names import read_existing_sort_and_artist

        assert read_existing_sort_and_artist(str(tmp_path / "nope.mp3")) == ("", "")


class TestAPayloadWithoutTheAlbumArtistStillCorrectsTheSort:
    """REPORTED: a normal file save (whose payload only carries the fields it is
    changing) left ``albumartistsort = Franz Ferdinand`` beside
    ``albumartist = Various Artists``. The payload had no album artist at all,
    so the derivation never ran."""

    def test_the_album_artist_comes_from_the_file_when_the_payload_omits_it(
        self, tmp_path
    ):
        from services.metadata.tag_file_service import _write_tags_to_file_impl

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Franz Ferdinand"},
        )

        # A track-level write: no ``album_artist`` / ``albumartist`` key.
        ok = _write_tags_to_file_impl(str(path), {"genre": "Rock"})

        assert ok is True
        assert _read_sort(path, "TSO2") == "Various Artists", (
            "the writer must read the album artist from the FILE when the "
            "payload does not carry it"
        )

    def test_a_hand_curated_sort_is_not_replaced(self, tmp_path):
        """CONTROL: an existing sort that is neither the derived value nor the
        track artist's is treated as deliberate and left alone."""
        from services.metadata.tag_file_service import _write_tags_to_file_impl

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Zzz Custom"},
        )

        _write_tags_to_file_impl(str(path), {"genre": "Rock"})

        assert _read_sort(path, "TSO2") == "Zzz Custom"

    def test_the_reader_returns_the_album_artist_too(self, tmp_path):
        from services.metadata.sort_names import read_existing_tags_for_sort

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Franz Ferdinand"},
        )

        assert read_existing_tags_for_sort(str(path)) == (
            "Franz Ferdinand",
            "Franz Ferdinand",
            "Various Artists",
        )


class TestTheSyncNoticesASortOnlyDifference:
    """The album sync only writes the fields that DIFFER, so a stale sort would
    never trigger a write on its own. These pin the correction into that loop."""

    def test_the_sync_reader_sees_the_sort_frame(self, tmp_path):
        from services.metadata.album_tag_sync_service import _read_file_values

        path = tmp_path / "track.mp3"
        _make_mp3(
            path,
            tags={"artist": "Franz Ferdinand", "albumartistsort": "Franz Ferdinand"},
        )

        assert _read_file_values(str(path)).get("albumartistsort") == "Franz Ferdinand"

    def test_the_correction_is_scheduled_from_the_db_and_file_values(self):
        from services.metadata.album_tag_sync_service import (
            _album_artist_sort_correction,
        )

        assert _album_artist_sort_correction(
            {"album_artist": "Various Artists", "artist": "Franz Ferdinand"},
            {"albumartistsort": "Franz Ferdinand", "artist": "Franz Ferdinand"},
        ) == "Various Artists"

    def test_a_correct_sort_needs_no_write(self):
        from services.metadata.album_tag_sync_service import (
            _album_artist_sort_correction,
        )

        assert _album_artist_sort_correction(
            {"album_artist": "Various Artists", "artist": "Franz Ferdinand"},
            {"albumartistsort": "Various Artists", "artist": "Franz Ferdinand"},
        ) == ""


class TestThePreCheckKnowsTheFrames:
    def test_sort_fields_map_to_real_frames_not_TXXX(self):
        from services.metadata.tag_file_service import _MP3_FRAME_FOR_FIELD

        assert _MP3_FRAME_FOR_FIELD["albumartistsort"] == "TSO2"
        assert _MP3_FRAME_FOR_FIELD["artistsort"] == "TSOP"

    def test_every_sort_field_has_a_frame_and_a_class(self):
        import mutagen.id3 as id3

        from services.metadata.tag_file_service import _ID3_SORT_FRAME

        for field, frame in _ID3_SORT_FRAME.items():
            assert hasattr(id3, frame), f"{field} -> {frame} is not a mutagen frame"
