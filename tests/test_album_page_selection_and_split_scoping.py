"""Two album-page scoping defects.

1. "Lookup MBID for selected" bound the rows to a release and wrote only the
   recording id, title, track/disc number and the three MBIDs. Year, release
   type, label, catalogue number, barcode and genres kept their old values, so
   the page still looked wrong after a successful match.

2. A split album (two release groups under one artist+album) rendered ONE group
   while every metadata operation read BOTH. "Current" values therefore came
   from whichever half sorted first, so a correct page could look wrong and an
   update could inherit the sibling release's fields. The halves must stay
   independent until the user presses "Merge … into this release".
"""

from __future__ import annotations

import pytest

import routes.musicbrainz_routes as mbr
from services.metadata.metadata_proposal_service import (
    _LOCAL_TRACKS_SCOPED_SQL,
    _LOCAL_TRACKS_SQL,
)


class TestTheSelectedApplyCarriesAlbumLevelMetadata:
    def test_the_column_map_covers_the_release_owned_fields(self) -> None:
        columns = mbr._mb_album_column_map()
        for field in (
            "album_recordlabel",
            "album_catalognumber",
            "album_barcode",
            "album_type",
            "album_originalyear",
            "release_year",
            "album_releasecountry",
            "album_genres",
        ):
            assert field in columns, f"{field} must be applied to the selection"

    @pytest.mark.parametrize(
        "identity_column",
        [
            "musicbrainz_albumid",
            "musicbrainz_album_mbid",
            "musicbrainz_releasegroupid",
            "musicbrainz_albumartistid",
        ],
    )
    def test_a_metadata_read_can_never_repoint_an_identity(
        self, identity_column: str
    ) -> None:
        """CONTROL: the ids are written explicitly, from the caller's choice."""
        assert identity_column not in mbr._mb_album_column_map().values(), (
            f"{identity_column} must not be a writable target of the album-level "
            "metadata pass — a read of one release must not re-point the rows"
        )

    def test_the_map_is_a_copy(self) -> None:
        """A caller mutating its map must not corrupt the module constant."""
        mapping = mbr._mb_album_column_map()
        mapping["album_recordlabel"] = "hacked"
        assert mbr._MB_ALBUM_FIELD_COLUMNS["album_recordlabel"] == "recordlabel"

    def test_every_mapped_column_is_a_real_tracks_column(self) -> None:
        """A typo here would be a 500 at runtime, not a wrong value."""
        from db.models import Track

        table_columns = {c.name for c in Track.__table__.columns}
        for field, column in mbr._mb_album_column_map().items():
            assert column in table_columns, (
                f"{field} maps to {column!r}, which is not a tracks column"
            )


class TestASplitAlbumIsReadPerRelease:
    def test_the_scoped_query_filters_on_the_release_group(self) -> None:
        assert "musicbrainz_releasegroupid" in _LOCAL_TRACKS_SCOPED_SQL
        assert ":release_group" in _LOCAL_TRACKS_SCOPED_SQL

    def test_the_unscoped_query_does_not(self) -> None:
        """CONTROL: the normal album path is unchanged."""
        assert "musicbrainz_releasegroupid" not in _LOCAL_TRACKS_SQL

    def test_unlinked_rows_stay_visible_in_a_scoped_read(self) -> None:
        """A never-linked track still belongs to the folder being edited."""
        assert "= ''" in _LOCAL_TRACKS_SCOPED_SQL, (
            "rows with no release group must not vanish from every repair"
        )

    def test_scoping_is_optional(self) -> None:
        """An empty group keeps the old behaviour (normal albums, no context)."""
        import inspect

        from services.metadata.metadata_proposal_service import _load_local_tracks

        signature = inspect.signature(_load_local_tracks)
        assert "release_group_mbid" in signature.parameters
        assert signature.parameters["release_group_mbid"].default == ""

    def test_the_proposal_accepts_the_page_release_group(self) -> None:
        import inspect

        from services.metadata.metadata_proposal_service import (
            propose_album_metadata,
        )

        signature = inspect.signature(propose_album_metadata)
        assert "release_group_mbid" in signature.parameters
        assert signature.parameters["release_group_mbid"].default == ""


class TestTheRouteThreadsTheGroupThrough:
    def test_album_routes_passes_it_to_the_proposal(self) -> None:
        import inspect

        import routes.album_routes as ar

        source = inspect.getsource(ar.api_album_musicbrainz_propose)
        assert "release_group_mbid" in source, (
            "the propose route must read the page's release group from the body"
        )
        assert "release_group_mbid=release_group_mbid" in source, (
            "and pass it into the proposal, or the read stays unscoped"
        )
