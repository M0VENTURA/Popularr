from services.albums.album_save_contract import AlbumSaveInput


def test_form_aliases_and_presence_are_captured():
    form = {
        "album_title": "Album",
        "album_artist": "Artist",
        "mbid": "release-1",
        "release_group_mbid": "group-1",
        "artist_mbid": "",
        "album_discogs_id": "123",
    }
    parsed = AlbumSaveInput.from_form(form)
    assert parsed.album_mbid == "release-1"
    assert parsed.album_mbid_field == "mbid"
    assert parsed.album_rg_mbid == "group-1"
    assert parsed.album_rg_field == "release_group_mbid"
    assert parsed.artist_mbid_present is True
    assert parsed.discogs_present is True


def test_genres_are_split_and_trimmed():
    parsed = AlbumSaveInput.from_form({
        "album_genres": "Rock, Alternative; Indie/ Pop \\ Electronic"
    })
    assert parsed.genres_list == [
        "Rock", "Alternative", "Indie", "Pop", "Electronic",
    ]


def test_album_artist_id_wins_over_track_artist_id():
    tracks = [
        {"musicbrainz_artistid": "track-artist"},
        {"musicbrainz_albumartistid": "album-artist"},
    ]
    assert AlbumSaveInput.displayed_artist_mbid(tracks) == "track-artist"
    assert AlbumSaveInput.displayed_artist_mbid([
        {"musicbrainz_albumartistid": "album-artist"},
        {"musicbrainz_artistid": "track-artist"},
    ]) == "album-artist"


def test_release_id_equal_to_group_is_flagged():
    parsed = AlbumSaveInput.from_form({
        "album_mbid": "same-uuid",
        "album_release_group_mbid": "SAME-UUID",
    })
    assert parsed.album_mbid_is_group is True
    clean = AlbumSaveInput.from_form({
        "album_mbid": "release-uuid",
        "album_release_group_mbid": "group-uuid",
    })
    assert clean.album_mbid_is_group is False


def test_staged_updates_are_parsed_and_malformed_is_ignored():
    parsed = AlbumSaveInput.from_form({
        "staged_track_updates": (
            '{"t1": {"changes": [{"field": "title", "value": "New"}]}}'
        )
    })
    assert parsed.staged_updates == {"t1": {"title": "New"}}
    assert AlbumSaveInput.from_form({"staged_track_updates": "not json"}).staged_updates == {}
