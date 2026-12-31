"""Playlist management routes.

Handles:
- Playlist file creation (.nsp).
- Navidrome playlist listing.
- Track search for playlist editing.
- Download session initiation for batch imports.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time

from quart import Blueprint, render_template, redirect, url_for, session, request, jsonify, send_file

from helpers.config_helpers import get_config

# ✅ Service imports
from services.playlists import (
    create_playlist_file,
    list_playlists,
    load_playlist,
    search_songs_in_db,
    start_download_session,
    match_playlist_tracks,
)


        
from services.playlists.playlist_matching_service import (
    match_playlist_tracks
)    

# -----------------------------------------------------------------------------
# Blueprint
# -----------------------------------------------------------------------------

playlists_bp = Blueprint("playlists", __name__)



# =============================================================================
# PLAYLIST DOWNLOAD SESSIONS (lightweight JSON-backed)
# =============================================================================

import json as _json
import os as _os
import uuid as _uuid
from datetime import datetime as _datetime


def _playlist_sessions_file() -> str:
    """State-dir path for the lightweight playlist download sessions file."""
    try:
        from helpers.config_helpers import get_state_directory
        return _os.path.join(get_state_directory(), "playlist_sessions.json")
    except Exception:
        return _os.environ.get("PLAYLIST_SESSIONS_FILE", "/data/playlist_sessions.json")


def _load_sessions() -> list[dict]:
    """Load all playlist download sessions from the JSON file."""
    path = _playlist_sessions_file()
    if not _os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as _fh:
            return _json.load(_fh)
    except Exception:
        return []


def _save_sessions(sessions: list[dict]) -> None:
    """Persist playlist download sessions to the JSON file."""
    path = _playlist_sessions_file()
    _os.makedirs(_os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as _fh:
        _json.dump(sessions, _fh, indent=2, default=str)


# ---------------------------------------------------------------------------
# GET /api/playlist-downloads
# ---------------------------------------------------------------------------

@playlists_bp.route("/api/playlist-downloads", methods=["GET"])
def api_playlist_downloads_list():
    """Return all active playlist download sessions."""
    sessions = _load_sessions()
    return jsonify({"sessions": sessions})


# ---------------------------------------------------------------------------
# POST /api/playlist-downloads/create
# ---------------------------------------------------------------------------

@playlists_bp.route("/api/playlist-downloads/create", methods=["POST"])
async def api_playlist_downloads_create():
    """Create a new playlist download session."""
    data = (await request.get_json(silent=True)) or {}
    session_name = str(data.get("session_name", "Unnamed Session")).strip()
    total_tracks = data.get("total_tracks")
    try:
        total_tracks = int(total_tracks) if total_tracks is not None else 0
    except (TypeError, ValueError):
        total_tracks = 0

    new_session = {
        "id": str(_uuid.uuid4()),
        "session_name": session_name or "Unnamed Session",
        "status": "active",
        "completed_tracks": 0,
        "total_tracks": total_tracks,
        "priority_queue": bool(data.get("priority_queue", False)),
        "created_at": _datetime.now().isoformat(),
    }

    sessions = _load_sessions()
    sessions.append(new_session)
    _save_sessions(sessions)

    return jsonify({"success": True, "session_id": new_session["id"]})

# =============================================================================
# UI ROUTES
# =============================================================================

@playlists_bp.route("/playlist-manager")
async def playlist_manager():
    # The standalone manager page was folded into the /playlists hub.
    return redirect(url_for("playlists.playlists_index"))


@playlists_bp.route("/playlist/import/csv")
async def playlist_importer_csv():
    return await render_template("playlists/importer_csv.html")


@playlists_bp.route("/playlists")
async def playlists_index():
    """Rebuilt Playlists page: all smart + regular playlists in one view."""
    return await render_template("playlists/index.html")


@playlists_bp.route("/playlists/browse")
async def playlists_browse():
    return redirect(url_for("playlists.playlists_index"))


# =============================================================================
# API ROUTES
# =============================================================================

# --------------------------------------------------
# IMPORT (JSON → DB MATCHING)
# --------------------------------------------------

@playlists_bp.route("/api/playlist/import", methods=["POST"])
async def api_playlist_import():
    try:
        data = (await request.get_json(silent=True)) or {}
        spotify_tracks = data.get("tracks", [])

        if not spotify_tracks:
            return jsonify({"error": "No tracks provided"}), 400

        from db.repositories.tracks import find_library_track

        def _match_track(track, cursor, **kwargs):
            """Match a single playlist track against the library."""
            library_track = find_library_track(
                artist=track.get("artist", ""),
                title=track.get("title", ""),
                album=track.get("album", ""),
                strict_album=False,
            )
            if library_track:
                return library_track, 1.0, "db_match"
            return None, 0.0, "unmatched"

        matched, missing, stats = match_playlist_tracks(
            spotify_tracks,
            _match_track
        )

        return jsonify({
            "success": True,
            "matched_tracks": matched,
            "missing_tracks": missing,
            "match_stats": stats
        })

    except Exception as e:
        logging.error(f"Playlist import error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# CSV IMPORT (Exportify → parse → queue-ready)
# --------------------------------------------------

def _queue_csv_tracks_as_album(tracks: list[dict], album_name: str) -> dict:
    """Queue every CSV track as ONE new album and return a summary.

    Requested: *"For the album creation. It should add all items to the download
    queue, and add them as a new album under either an artist (if it's a single
    artist) or Various Artists (if it's a compilation). The setting to not search
    album release should automatically be ticked when the album is created."*

    The album artist is a SINGLE value for the whole group (that is what makes it
    one album), so it is decided here rather than per row:
      * every track credits the SAME non-generic artist  -> that artist
      * anything else (mixed artists, or a "Various Artists" credit) -> Various Artists

    Each row keeps its own ``artist`` (the performer) so the queue searches for the
    right recording; ``album``/``album_artist`` are forced to the one album. Rows
    carry ``metadata.album_lookup_skip`` so the "Do not search album release" flag
    is applied once the imported files create their ``tracks`` rows
    (``persist_import_metadata``), which is the earliest it can exist.
    """
    import re as _re

    from helpers.config_helpers import _GENERIC_COMPILATION_ARTISTS
    from services.queue.queue_processing_service import queue_add_batch

    def _norm(value: str) -> str:
        return _re.sub(r"\s+", " ", str(value or "").strip().casefold())

    credits = []
    for track in tracks:
        credit = str(track.get("album_artist") or track.get("artist") or "").strip()
        if credit:
            credits.append(credit)
    distinct = {_norm(c) for c in credits}
    if len(distinct) == 1:
        only = credits[0]
        if _norm(only) not in _GENERIC_COMPILATION_ARTISTS:
            album_artist = only
            is_compilation = False
        else:
            album_artist = "Various Artists"
            is_compilation = True
    else:
        album_artist = "Various Artists"
        is_compilation = True

    slug = (_re.sub(r"[^A-Za-z0-9]+", "_", album_name).strip("_")[:80]) or "import"
    items = []
    for index, track in enumerate(tracks, start=1):
        artist = str(track.get("artist") or "").strip()
        title = str(track.get("title") or "").strip()
        if not title:
            continue
        items.append({
            "artist": artist or album_artist,
            "title": title,
            "album": album_name,
            "album_artist": album_artist,
            "track_number": index,
            "duration": track.get("duration_s"),
            "year": track.get("year"),
            "source": "soulseek",
            "import_type": "song",
            "import_group": slug,
            "metadata": {
                "album_lookup_skip": True,
                "track_artist": artist or album_artist,
                "album_artist": album_artist,
                "release_title": album_name,
            },
        })

    result = queue_add_batch({
        "items": items,
        "import_group": slug,
        "import_type": "song",
        "source": "soulseek",
    })
    logging.info(
        "CSV album import '%s' (%s): %d queued, %d skipped, %d failed",
        album_name, album_artist,
        result.get("added", 0), result.get("skipped", 0), result.get("failed", 0),
    )
    return {
        "success": True,
        "mode": "album",
        "album": album_name,
        "album_artist": album_artist,
        "is_compilation": is_compilation,
        "total": len(items),
        "queued": result.get("added", 0),
        "skipped": result.get("skipped", 0),
        "failed": result.get("failed", 0),
        "import_group": slug,
    }


@playlists_bp.route("/api/playlist/import/csv", methods=["POST"])
async def api_playlist_import_csv():
    """Import a playlist from an Exportify-exported CSV file (multipart).
        playlist_name        – import name (required)
        playlist_description – optional description
        target_user          – optional Navidrome user
        skip_matching        – "true" returns the parsed tracks only; the
                               Downloads page and /playlist/import/csv page
                               use this, then batch-queue the tracks as one
                               album group (import_group = playlist name,
                               album_artist = caller-chosen, default
                               "Various Artists")

    Exportify columns parsed: Track Name, Artist Name(s), Album Name,
    Album Artist, ISRC, Spotify URI, Duration (ms), Release Date, Genres,
    Record Label, Popularity, Explicit.  Semicolon-joined multi-artist
    fields are reduced to the primary artist so queue matching stays clean.
    """
    try:
        import csv
        import io
        import re

        form = await request.form
        files = await request.files

        uploaded_file = files.get("file")
        if uploaded_file is None or not uploaded_file.filename:
            return jsonify({"error": "No file uploaded"}), 400
        if not uploaded_file.filename.lower().endswith(".csv"):
            return jsonify({"error": "Only .csv files are supported"}), 400

        playlist_name = str(form.get("playlist_name") or "").strip()
        playlist_description = str(form.get("playlist_description") or "").strip()
        target_user = str(form.get("target_user") or "").strip()
        if not playlist_name:
            return jsonify({"error": "playlist_name is required"}), 400

        # Strip the UTF-8 BOM if present, then normalise header names.
        content = uploaded_file.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
        normalised = {(h or "").lower().strip(): h for h in (reader.fieldnames or [])}

        def col(aliases):
            """Return the actual header name for the first matching alias."""
            for alias in aliases:
                if alias in normalised:
                    return normalised[alias]
            return None

        title_col = col(["track name", "name", "title"])
        artist_col = col(["artist name(s)", "artist names", "artist name", "artist", "artists"])
        album_col = col(["album name", "album"])
        album_artist_col = col(["album artist", "album_artist", "albumartist"])
        isrc_col = col(["isrc"])
        uri_col = col(["spotify uri", "track uri", "uri"])
        duration_col = col(["duration (ms)", "duration_ms", "duration"])
        date_col = col(["release date", "release_date", "date"])
        genres_col = col(["genres", "genre"])
        label_col = col(["record label", "label"])
        popularity_col = col(["popularity"])
        explicit_col = col(["explicit"])

        if not title_col or not artist_col:
            return jsonify({
                "error": "CSV must contain at least 'Track Name' and 'Artist Name(s)' columns. "
                         "Please export using Exportify (exportify.net)."
            }), 400

        def _extract_year(date_str):
            """First 4-digit year found in a date string (or None)."""
            if not date_str:
                return None
            m = re.search(r"\b(\d{4})\b", str(date_str))
            return m.group(1) if m else None

        tracks_from_csv = []
        for row in reader:
            title = (row.get(title_col) or "").strip()
            artist = (row.get(artist_col) or "").strip()
            if not title and not artist:
                continue  # skip blank rows

            # Exportify joins multi-artist tracks with semicolons — keep the
            # primary artist so matching and Soulseek searches stay clean.
            if ";" in artist:
                artist = artist.split(";")[0].strip()
            raw_album_artist = (row.get(album_artist_col) or "").strip() if album_artist_col else ""
            album_artist = raw_album_artist or artist

            duration_s = None
            if duration_col:
                raw_dur = (row.get(duration_col) or "").strip()
                try:
                    duration_s = int(round(float(raw_dur) / 1000)) if raw_dur else None
                except (TypeError, ValueError):
                    duration_s = None

            tracks_from_csv.append({
                "title": title,
                "artist": artist,
                "album_artist": album_artist,
                "album": (row.get(album_col) or "").strip() if album_col else "",
                "isrc": (row.get(isrc_col) or "").strip() if isrc_col else "",
                "spotify_id": (row.get(uri_col) or "").strip().split(":")[-1] if uri_col else "",
                "duration_s": duration_s,
                "year": _extract_year(row.get(date_col)) if date_col else None,
                "genres": (row.get(genres_col) or "").strip() if genres_col else "",
                "record_label": (row.get(label_col) or "").strip() if label_col else "",
                "popularity": (row.get(popularity_col) or "").strip() if popularity_col else "",
                "explicit": (row.get(explicit_col) or "").strip().upper() if explicit_col else "",
                "album_lookup_skip": True,
            })

        if not tracks_from_csv:
            return jsonify({"error": "No tracks found in CSV"}), 400

        skip_matching = str(form.get("skip_matching") or "").lower() in ("true", "1", "yes")
        if skip_matching:
            logging.info(
                "CSV parse-only (skip_matching) for '%s': %d tracks parsed",
                playlist_name, len(tracks_from_csv),
            )
            return jsonify({
                "success": True,
                "all_tracks": tracks_from_csv,
                "total": len(tracks_from_csv),
            })

        # ⭐ ALBUM MODE — queue every track as one new album instead of matching
        # against the library and building a playlist.
        mode = str(form.get("mode") or "playlist").strip().lower()
        if mode == "album":
            album_name = str(form.get("album_name") or playlist_name).strip() or playlist_name
            return jsonify(_queue_csv_tracks_as_album(tracks_from_csv, album_name))

        # Library matching: ISRC first, then normalised artist+title.
        from db.repositories.tracks import find_library_track
        from sqlalchemy import text as _text
        from db.engine import db_session

        matched_tracks = []
        missing_tracks = []
        match_stats = {"isrc": 0, "fuzzy": 0, "strict": 0, "unmatched": 0}

        for track in tracks_from_csv:
            library_track = None
            strategy = "fuzzy"
            if track.get("isrc"):
                with db_session() as session:
                    row = session.execute(
                        _text(
                            "SELECT * FROM tracks "
                            "WHERE isrc = :isrc AND file_path IS NOT NULL AND file_path <> '' LIMIT 1"
                        ),
                        {"isrc": track["isrc"]},
                    ).fetchone()
                    if row:
                        library_track = dict(row._mapping)
                        strategy = "isrc"
            if library_track is None:
                library_track = find_library_track(
                    artist=track["artist"],
                    title=track["title"],
                    album=track.get("album") or None,
                    strict_album=False,
                )
                if library_track:
                    strategy = "strict"

            if library_track:
                from services.metadata.album_missing_service import (
                    compare_csv_track_to_library,
                )

                # No album-artist exemption here: a playlist export's Artist
                # column is the TRACK artist. Suppressing a difference because
                # it equals the album artist (as an album tracklist might) would
                # hide exactly the wrong match this comparison is for.
                comparison = compare_csv_track_to_library(
                    track, library_track, ""
                )
                matched_tracks.append({
                    "id": library_track.get("id"),
                    "title": library_track.get("title"),
                    "artist": library_track.get("artist"),
                    "album": library_track.get("album"),
                    "stars": library_track.get("stars"),
                    "file_path": library_track.get("file_path"),
                    "duration_s": library_track.get("duration"),
                    "confidence": 1.0,
                    "strategy": strategy,
                    **comparison,
                })
                match_stats[strategy] += 1
            else:
                missing_tracks.append({
                    "title": track["title"],
                    "artist": track["artist"],
                    "album_artist": track.get("album_artist", ""),
                    "album": track["album"],
                    "spotify_id": track["spotify_id"],
                    "isrc": track["isrc"],
                    "best_score": 0.0,
                    "duration_s": track.get("duration_s"),
                    "year": track.get("year"),
                    "genres": track.get("genres"),
                    "record_label": track.get("record_label"),
                    "popularity": track.get("popularity"),
                    "explicit": track.get("explicit"),
                    "album_lookup_skip": True,
                })
                match_stats["unmatched"] += 1

        from helpers.config_helpers import get_config
        slskd_enabled = bool(get_config().get("slskd", {}).get("enabled", False))

        logging.info(
            "CSV playlist import '%s': matched %d/%d tracks (ISRC=%d, strict=%d)",
            playlist_name, len(matched_tracks), len(tracks_from_csv),
            match_stats["isrc"], match_stats["strict"],
        )
        return jsonify({
            "success": True,
            "playlist_name": playlist_name,
            "playlist_description": playlist_description,
            "target_user": target_user,
            "matched_tracks": matched_tracks,
            "missing_tracks": missing_tracks,
            "slskd_enabled": slskd_enabled,
            "message": f"Matched {len(matched_tracks)}/{len(tracks_from_csv)} tracks",
            "match_stats": match_stats,
        })
    except UnicodeDecodeError:
        return jsonify({"error": "Could not decode CSV file. Please save it as UTF-8."}), 400
    except Exception as exc:
        logging.error("CSV playlist import error: %s", exc, exc_info=True)
        return jsonify({"error": f"An error occurred while processing the CSV file: {exc}"}), 500


# --------------------------------------------------
# CREATE (NSP FILE)
# --------------------------------------------------

@playlists_bp.route("/api/playlist/create-custom", methods=["POST"])
async def api_playlist_create_custom():
    """Create or update a NAVIDROME playlist from the CSV import's matched tracks.

    ⚠️ THE BUTTON POINTED AT A ROUTE THAT DID NOT EXIST. ``csv-import.js``'s
    ``createPlaylist()`` posts here, so "Create Playlist" always failed with a
    404. It now creates (or updates in place) a real Navidrome playlist via the
    Subsonic API, using the library track ids the import already matched.
    """
    data = (await request.get_json(silent=True)) or {}
    name = str(data.get("name") or data.get("playlist_name") or "").strip()
    user = str(data.get("user") or "").strip()
    songs = data.get("songs") or data.get("matched_tracks") or []
    if not name:
        return jsonify({"success": False, "error": "Playlist name is required"}), 400
    song_ids = [
        str((song or {}).get("id") or "").strip()
        for song in songs
        if str((song or {}).get("id") or "").strip()
    ]
    if not song_ids:
        return jsonify({"success": False, "error": "No matched tracks to add"}), 400

    try:
        from services.favourites_service import (
            get_navidrome_client_for_active_user,
            get_navidrome_client_for_user,
        )
        from services.playlists.playlist_navidrome_service import sync_playlist_by_name

        client = (
            get_navidrome_client_for_user(user)
            if user else get_navidrome_client_for_active_user()
        )
        if client is None:
            return jsonify({
                "success": False,
                "error": "No Navidrome server is configured for that user.",
            }), 400

        result = sync_playlist_by_name(client, name, song_ids)
        if result.get("success") is False:
            return jsonify({
                "success": False,
                "error": result.get("error") or "Navidrome rejected the playlist",
            }), 502
        return jsonify({
            "success": True,
            "playlist": name,
            "track_count": len(song_ids),
            "created": int(result.get("created") or 0),
            "updated": int(result.get("updated") or 0),
            "unchanged": int(result.get("unchanged") or 0),
            "message": f"Playlist '{name}' saved with {len(song_ids)} track(s)",
        })
    except Exception as exc:
        logging.error("Create custom playlist failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlists/similar-tracks", methods=["POST"])
async def api_playlists_similar_tracks():
    data = (await request.get_json(silent=True)) or {}
    seed_ids = data.get("seed_ids") or data.get("track_ids") or []
    if isinstance(seed_ids, str):
        seed_ids = [seed_ids]
    try:
        limit = int(data.get("limit") or 30)
    except (TypeError, ValueError):
        limit = 30

    def _optional_int(key: str) -> int | None:
        raw = data.get(key)
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _optional_bool(key: str) -> bool | None:
        raw = data.get(key)
        if raw in (None, ""):
            return None
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}

    try:
        from services.playlists.similar_track_playlist_service import (
            find_similar_tracks,
        )

        result = await asyncio.to_thread(
            find_similar_tracks,
            [str(value) for value in seed_ids],
            limit=limit,
            mix_mode=str(data.get("mix_mode") or "discovery"),
            exclude_seed_artists=_optional_bool("exclude_seed_artists"),
            max_per_artist=_optional_int("max_per_artist"),
            max_per_album=_optional_int("max_per_album"),
            max_per_seed_artist=_optional_int("max_per_seed_artist"),
        )
        return jsonify(result)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logging.error("Similar tracks lookup failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlist/create", methods=["POST"])
async def api_playlist_create():
    try:
        data = (await request.get_json(silent=True)) or {}

        name = data.get("playlist_name")
        description = data.get("playlist_description", "")
        tracks = data.get("matched_tracks", [])

        if not name or not tracks:
            return jsonify({"error": "Missing data"}), 400

        # ``format`` selects the file type: "m3u" writes a regular .m3u into
        # the Playlists folder (needs file paths), "nsp" writes a smart-
        # playlist JSON (legacy default).
        file_format = str(data.get("format") or "nsp").lower()
        if file_format == "m3u":
            from services.playlists.playlist_service import create_m3u_file
            m3u_tracks = []
            for t in tracks:
                if not (t.get("file_path") or "").strip():
                    continue
                m3u_tracks.append({
                    "file_path": t["file_path"],
                    "title": t.get("title") or "",
                    "artist": t.get("artist") or "",
                    "duration": t.get("duration_s") or t.get("duration") or 0,
                })
            file_path = create_m3u_file(name, m3u_tracks)
            if not file_path:
                return jsonify({"error": "No tracks with file paths could be written"}), 400
            return jsonify({
                "success": True,
                "file_path": file_path,
                "track_count": len(m3u_tracks),
            }), 201

        track_ids = [t["id"] for t in tracks if t.get("id")]

        file_path = create_playlist_file(name, description, track_ids)

        return jsonify({
            "success": True,
            "file_path": file_path,
            "track_count": len(track_ids)
        }), 201

    except Exception as e:
        logging.error(f"Playlist create error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# NAVIDROME LIST
# --------------------------------------------------

@playlists_bp.route("/api/playlist/list")
def api_playlist_list():
    try:
        cfg = get_config()
        nav = cfg.get("navidrome", {})

        playlists = list_playlists(
            nav.get("base_url"),
            nav.get("user"),
            nav.get("pass")
        )

        return jsonify({"playlists": playlists})

    except Exception as e:
        logging.error(f"List playlists error: {e}")
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# NAVIDROME LOAD
# --------------------------------------------------

@playlists_bp.route("/api/playlist/load", methods=["POST"])
async def api_playlist_load():
    try:
        data = (await request.get_json(silent=True)) or {}
        playlist_id = data.get("playlist_id")

        if not playlist_id:
            return jsonify({"error": "Missing playlist_id"}), 400

        cfg = get_config()
        nav = cfg.get("navidrome", {})

        playlist = load_playlist(
            nav.get("base_url"),
            nav.get("user"),
            nav.get("pass"),
            playlist_id
        )

        return jsonify({"success": True, "playlist": playlist})

    except Exception as e:
        logging.error(f"Load playlist error: {e}")
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# SEARCH SONGS
# --------------------------------------------------

@playlists_bp.route("/api/playlist/search-songs", methods=["POST"])
async def api_playlist_search():
    try:
        data = (await request.get_json(silent=True)) or {}
        query = data.get("query", "").strip()

        if not query:
            return jsonify({"error": "Query required"}), 400

        results = search_songs_in_db(query)

        return jsonify({"songs": results})

    except Exception as e:
        logging.error(f"Search error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# DOWNLOAD SESSION
# --------------------------------------------------

@playlists_bp.route("/api/playlist/session", methods=["POST"])
async def api_playlist_session():
    try:
        data = (await request.get_json(silent=True)) or {}
        tracks = data.get("tracks", [])
        playlist_name = data.get("playlist_name", "Imported Playlist")

        if not tracks:
            return jsonify({"error": "No tracks"}), 400

        session = start_download_session(
            name=playlist_name,
            user="default",
            total=len(tracks),
            priority=False,
        )

        return jsonify({
            "success": True,
            "session": session,
        })

    except Exception as e:
        logging.error(f"Session error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------
# RECOMMENDED PLAYLISTS
# --------------------------------------------------

@playlists_bp.route("/api/recommended-playlists", methods=["GET"])
def api_recommended_playlists():
    """Get recommended playlists from Last.fm / ListenBrainz.

    Returns empty recommendations gracefully when APIs are unavailable.
    """
    try:
        cfg = get_config()
        lastfm_cfg = cfg.get("api_integrations", {}).get("lastfm", {})
        api_key = lastfm_cfg.get("api_key", "")

        from services.playlists.recommendation_service import PlaylistRecommender
        from db.engine import db_session

        lf_client = None
        if api_key and lastfm_cfg.get("enabled", True):
            from api_clients.lastfm import LastFmClient
            lf_client = LastFmClient(api_key)

        recommender = PlaylistRecommender(lastfm_client=lf_client, db_connection=db_session)
        recommendations = recommender.get_recommendations()

        return jsonify({"success": True, "recommendations": recommendations})
    except Exception as exc:
        logging.error("Failed to fetch recommended playlists: %s", exc, exc_info=True)
        return jsonify({"success": True, "recommendations": {}})


@playlists_bp.route("/api/recommended-playlists/create", methods=["POST"])
async def api_recommended_playlists_create():
    """Create a Navidrome playlist from a recommendation category/type."""
    data = (await request.get_json(silent=True)) or {}
    category = data.get("category", "")
    playlist_type = data.get("type", "")

    if not category or not playlist_type:
        return jsonify({"success": False, "error": "category and type required"}), 400

    try:
        cfg = get_config()
        lastfm_cfg = cfg.get("api_integrations", {}).get("lastfm", {})
        api_key = lastfm_cfg.get("api_key", "")

        from services.playlists.recommendation_service import PlaylistRecommender
        from db.engine import db_session

        lf_client = None
        if api_key and lastfm_cfg.get("enabled", True):
            from api_clients.lastfm import LastFmClient
            lf_client = LastFmClient(api_key)

        recommender = PlaylistRecommender(lastfm_client=lf_client, db_connection=db_session)

        # Re-fetch recommendations and find matching playlist
        recs = recommender.get_recommendations()
        category_recs = recs.get(category, []) if isinstance(recs, dict) else []
        target = None
        for p in category_recs:
            if isinstance(p, dict) and p.get("type") == playlist_type:
                target = p
                break

        if not target:
            return jsonify({"success": False, "error": f"No playlist found for {category}/{playlist_type}"}), 404

        track_ids = target.get("track_ids", [])
        playlist_name = target.get("name", f"{category} - {playlist_type}")

        from services.playlists import create_playlist_file
        file_path = create_playlist_file(playlist_name, target.get("description", ""), track_ids)

        return jsonify({
            "success": True,
            "playlist": {
                "name": playlist_name,
                "file_path": file_path,
                "track_count": len(track_ids),
            }
        })
    except Exception as exc:
        logging.error("Failed to create recommended playlist: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


# =============================================================================
# PLAYLIST INDEX (rebuilt /playlists page)
# =============================================================================

@playlists_bp.route("/api/playlists/all")
def api_playlists_all():
    """Return every playlist in the system.

    Smart playlists come from .nsp files in the Playlists directory (with
    their file name/path); anything else is a Navidrome smart/regular
    playlist fetched from the Subsonic API.  .nsp files win over same-named
    Navidrome entries so the file-backed version (which we can rename) is
    shown.
    """
    try:
        from routes.navidrome import get_navidrome_client
        from services.playlists.playlist_service import list_nsp_playlists

        file_playlists = list_nsp_playlists()
        file_names = {entry["name"].strip().lower(): entry for entry in file_playlists}
        managed_types = _managed_type_lookup()

        client = get_navidrome_client()
        nav_playlists = []
        if client:
            try:
                # Opening the Playlists page is an explicit user read; do not
                # let a running Navidrome import silently defer getPlaylists
                # and render the page with only the local file playlists.
                try:
                    client.bypass_import_gate = True
                except Exception:
                    pass
                nav_playlists = client.fetch_all_playlists() or []
            except Exception as exc:
                logging.error("Failed to fetch Navidrome playlists: %s", exc, exc_info=True)

        nav_cover_by_name = {
            str(item.get("name") or "").strip().lower(): str(
                item.get("coverArt") or ""
            ).strip()
            for item in nav_playlists
            if str(item.get("name") or "").strip()
        }

        merged = []
        for entry in file_playlists:
            is_m3u = entry.get("kind") == "m3u"
            merged.append({
                "id": f"file::{entry['file_name']}",
                "source": "file",
                "type": "regular" if is_m3u else "smart",
                "name": entry["name"],
                "file_name": entry["file_name"],
                "file_path": entry["file_path"],
                "comment": entry["comment"],
                "track_count": entry["track_count"],
                "rule_based": entry["rule_based"],
                "kind": entry.get("kind", "nsp"),
                "managed_type": None,
                "cover_art_url": _playlist_cover_url(
                    "file",
                    f"file::{entry['file_name']}",
                    entry["file_path"],
                    entry["name"],
                    cover_id=nav_cover_by_name.get(entry["name"].strip().lower(), ""),
                ),
            })

        for nav in nav_playlists:
            name = str(nav.get("name") or "").strip()
            if not name or name.strip().lower() in file_names:
                continue  # already shown as a file-backed smart playlist
            nav_type = nav.get("type")
            if nav_type not in ("smart", "regular"):
                from api_clients.navidrome import NavidromeClient

                nav_type = (
                    "smart" if NavidromeClient._is_smart_playlist(nav) else "regular"
                )
            merged.append({
                "id": str(nav.get("id") or ""),
                "source": "navidrome",
                "type": nav_type,
                "name": name,
                "file_name": None,
                "file_path": None,
                "comment": str(nav.get("comment") or ""),
                "track_count": int(nav.get("songCount") or 0) or len(nav.get("entry") or []),
                "rule_based": bool(nav.get("criteria")),
                "managed_type": _managed_type_for(name, managed_types),
                "cover_art_url": _playlist_cover_url(
                    "navidrome",
                    str(nav.get("id") or ""),
                    None,
                    name,
                    cover_id=str(nav.get("coverArt") or "").strip(),
                ),
            })

        merged.sort(key=lambda item: (item["type"] != "smart", item["name"].lower()))
        return jsonify({
            "playlists": merged,
            "navidrome_configured": bool(client),
            "ai_cover_available": _ai_cover_available(),
        })
    except Exception as exc:
        # Never let an exception escape to an HTML error page — the frontend
        # expects JSON and would choke on a rendered template.
        logging.error("Failed to list playlists: %s", exc, exc_info=True)
        return jsonify({"error": f"Failed to list playlists: {exc}", "playlists": []}), 500


# =============================================================================
# PLAYLIST COVER ART
# =============================================================================
#
# Every playlist thumbnail goes through ``/api/playlist/art`` rather than
# pointing the browser at Navidrome directly:
#
#   * the browser has no Navidrome session, and ``getCoverArt`` needs the
#     Subsonic credentials — an ``<img src>`` cannot carry them;
#   * which playlist maps to which Navidrome cover is a SERVER decision (a
#     file-backed smart playlist is only a name until Navidrome is asked).
#
# The proxy answers with the placeholder SVG on any miss, so a playlist with no
# art renders as a neutral tile instead of a broken image.

def _managed_type_lookup() -> dict[str, str]:
    """``playlist name (casefolded) -> managed_type`` from the playlist index.

    Empty when the index is unavailable; callers then fall back to the naming
    rules so a freshly generated playlist is still recognised.
    """
    try:
        from db.repositories.playlists import managed_playlist_types

        return managed_playlist_types() or {}
    except Exception as exc:
        logging.debug("Managed playlist type lookup failed: %s", exc)
        return {}


def _managed_type_for(name: str, index: dict[str, str]) -> str | None:
    """The ownership type of a playlist, or ``None`` for a user-made one.

    The playlist index is authoritative (the scan records what it actually
    built); the naming rules are the fallback for a playlist that exists but has
    not been indexed yet.
    """
    key = str(name or "").strip().casefold()
    if not key:
        return None
    recorded = str(index.get(key) or "").strip()
    if recorded:
        return recorded
    try:
        from services.playlists.playlist_taxonomy import classify_managed_playlist

        return classify_managed_playlist(name)
    except Exception:
        return None


def _ai_cover_available() -> bool:
    """True when the Regenerate button should be shown.

    Both halves must be configured: the Gemini integration (billable, off with
    no key by default) and the cover toggle. The button is hidden otherwise —
    offering an action that can only fail is worse than not offering it.
    """
    try:
        from helpers.config_helpers import get_gemini_config, get_genre_cover_config

        gem = get_gemini_config()
        cfg = get_genre_cover_config()
        return bool(gem["enabled"] and gem["api_key"] and cfg["enabled"])
    except Exception as exc:
        logging.debug("AI cover availability check failed: %s", exc)
        return False


def _playlist_cover_url(
    source: str,
    playlist_id: str,
    file_path: str | None,
    name: str,
    cover_id: str = "",
) -> str:
    """The in-app URL for a playlist's thumbnail (query params, cacheable)."""
    from urllib.parse import urlencode

    params = {"source": source, "id": playlist_id, "name": name or ""}
    if file_path:
        params["file_path"] = file_path
    if cover_id:
        params["cover_id"] = cover_id
    return f"/api/playlist/art?{urlencode(params)}"



@playlists_bp.route("/api/playlists/generate/recommendations", methods=["POST"])
async def api_playlists_generate():
    """Generate a recommendations playlist from Last.fm / ListenBrainz.

    Candidates are grounded in the library's top artists, matched against the
    local tracks table, written to an ``{name}.m3u`` when matches exist, and
    missing tracks are queued to Soulseek via ``queue_add``.  The work runs in
    a worker thread (``asyncio.to_thread``) so the per-source API throttling
    (Last.fm ~3 req/s, ListenBrainz 1 req/s) never blocks the event loop.
    """
    try:
        data = (await request.get_json(silent=True)) or {}
        source = str(data.get("source") or "both").strip().lower()
        name = str(data.get("name") or "Recommended Mix").strip()
        limit = max(1, min(int(data.get("limit") or 12), 25))
        if source not in ("lastfm", "listenbrainz", "both"):
            return jsonify({"error": "source must be 'lastfm', 'listenbrainz' or 'both'"}), 400

        from services.playlists.generator_service import generate_recommendations
        result = await asyncio.to_thread(generate_recommendations, source, name, limit)
        return jsonify(result)
    except Exception as exc:
        logging.error("Playlist generation failed: %s", exc, exc_info=True)
        return jsonify({"error": f"Playlist generation failed: {exc}"}), 500


class _PlaylistTracksError(Exception):
    """Raised by ``_fetch_playlist_tracks`` for user-facing failures."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _fetch_playlist_tracks(source: str, playlist_id: str, file_path: str) -> tuple[dict, list[dict]]:
    """Resolve one playlist into ``(meta, tracks)``.

    ``source`` selects the backend: ``file`` reads the .nsp JSON directly
    (falling back to a Navidrome name lookup for rule-based files), while
    ``navidrome`` loads the playlist from the Subsonic API.  Raises
    ``_PlaylistTracksError`` for missing or unknown input.
    """
    from routes.navidrome import get_navidrome_client
    from services.playlists.playlist_service import read_nsp_playlist

    if source == "file":
        file_path = str(file_path or "")
        if not file_path or not _os.path.exists(file_path):
            raise _PlaylistTracksError("Playlist file not found", 404)
        # Path-traversal guard: only files inside the Playlists directory may
        # be read/exported — never arbitrary paths on disk.
        from services.playlists.playlist_service import is_safe_playlist_path
        if not is_safe_playlist_path(file_path):
            raise _PlaylistTracksError("Invalid playlist file path", 400)

        # Generated .m3u playlists are plain text — parse directly.
        if str(file_path).lower().endswith((".m3u", ".m3u8")):
            from services.playlists.playlist_service import read_m3u_file
            return ({
                "id": playlist_id,
                "source": "file",
                "type": "regular",
                "name": _os.path.splitext(_os.path.basename(file_path))[0],
                "file_name": _os.path.basename(file_path),
                "file_path": file_path,
                "comment": "Generated playlist",
                "rule_based": False,
            }, read_m3u_file(file_path))

        playlist = read_nsp_playlist(file_path)
        if not playlist:
            raise _PlaylistTracksError("Could not read playlist file", 500)

        tracks = playlist.get("_tracks") or []
        if not tracks:
            # Rule-based or trackIds-only: let Navidrome resolve the entries.
            client = get_navidrome_client()
            if client:
                try:
                    found = client.find_playlist_by_name(playlist.get("name") or "")
                    if found:
                        detail = client.fetch_playlist(found.get("id"))
                        tracks = detail.get("tracks") or []
                except Exception as exc:
                    logging.error("Failed to resolve rule-based playlist via Navidrome: %s", exc, exc_info=True)

        return ({
            "id": playlist_id,
            "source": "file",
            "type": "smart",
            "name": playlist.get("name"),
            "file_name": playlist.get("_file_name"),
            "file_path": playlist.get("_file_path"),
            "comment": playlist.get("comment") or "",
            "rule_based": bool(playlist.get("rules")),
        }, tracks)

    if source == "navidrome":
        client = get_navidrome_client()
        if not client:
            raise _PlaylistTracksError("Navidrome not configured", 400)
        try:
            client.bypass_import_gate = True
        except Exception:
            pass
        playlist = client.fetch_playlist(playlist_id)
        if not playlist:
            raise _PlaylistTracksError("Playlist not found", 404)
        tracks = []
        for entry in playlist.get("tracks") or []:
            if not isinstance(entry, dict):
                continue
            tracks.append({
                "id": str(entry.get("id") or ""),
                "title": str(entry.get("title") or entry.get("name") or ""),
                "artist": str(entry.get("artist") or ""),
                "album": str(entry.get("album") or ""),
                "duration": entry.get("duration"),
                "rating": entry.get("userRating") or entry.get("rating"),
            })
        return ({
            "id": playlist_id,
            "source": "navidrome",
            "type": playlist.get("type") if playlist.get("type") in ("smart", "regular") else "regular",
            "name": playlist.get("name"),
            "file_name": None,
            "file_path": None,
            "comment": playlist.get("comment") or "",
            "rule_based": False,
        }, tracks)

    raise _PlaylistTracksError("Unknown playlist source", 400)


@playlists_bp.route("/api/playlists/tracks", methods=["POST"])
async def api_playlists_tracks():
    """Return the track list of one playlist.

    ``source`` selects the backend: ``file`` reads the .nsp JSON directly
    (falling back to a Navidrome name lookup for rule-based files), while
    ``navidrome`` loads the playlist from the Subsonic API.
    """
    try:
        data = (await request.get_json(silent=True)) or {}
        meta, tracks = _fetch_playlist_tracks(
            str(data.get("source") or ""),
            str(data.get("id") or ""),
            str(data.get("file_path") or ""),
        )
        return jsonify({"playlist": meta, "tracks": tracks})
    except _PlaylistTracksError as exc:
        return jsonify({"error": exc.message}), exc.status
    except Exception as exc:
        logging.error("Failed to load playlist tracks: %s", exc, exc_info=True)
        return jsonify({"error": f"Failed to load playlist tracks: {exc}", "tracks": []}), 500


# -----------------------------------------------------------------------------
# ADD TRACK TO PLAYLIST (album/track page picker)
# -----------------------------------------------------------------------------

def _resolve_navidrome_playlist_for_art(
    source: str, playlist_id: str, file_path: str, name: str
) -> dict | None:
    """The Navidrome playlist a thumbnail request refers to, or None.

    A file-backed playlist has no Navidrome id of its own, so it is resolved by
    NAME — the same lookup ``_fetch_playlist_tracks`` uses for a rule-based
    ``.nsp``. Failure is a normal outcome (an unimported playlist has no cover),
    so every path returns None rather than raising.
    """
    from routes.navidrome import get_navidrome_client

    client = get_navidrome_client()
    if not client:
        return None
    try:
        if source == "navidrome":
            if not playlist_id:
                return None
            return client.fetch_playlist(playlist_id) or None
        lookup = str(name or "").strip()
        if not lookup:
            return None
        return client.find_playlist_by_name(lookup)
    except Exception as exc:
        logging.debug("Playlist art lookup failed: %s", exc)
        return None


@playlists_bp.route("/api/playlist/art", methods=["GET"])
async def api_playlist_art():
    """Serve one playlist's cover art.

    The browser cannot fetch this itself — Navidrome's ``getCoverArt`` needs the
    Subsonic credentials and an ``<img src>`` cannot carry them.

    ⚠️ The cover id comes from the PLAYLIST payload's own ``coverArt`` field,
    not from the playlist id. ``getCoverArt`` expects a coverArt ID
    (``pl-<hash>`` for a playlist with uploaded art); passing the playlist id
    would 404 or return an unrelated image.
    """
    from services.enrichment.album_art_service import get_album_art_placeholder_svg

    source = str(request.args.get("source") or "navidrome").strip()
    playlist_id = str(request.args.get("id") or "").strip()
    file_path = str(request.args.get("file_path") or "").strip()
    name = str(request.args.get("name") or "").strip()
    cover_id = str(request.args.get("cover_id") or "").strip()

    try:
        from services.playlists.playlist_cover_cache import load_playlist_cover

        cached = load_playlist_cover(name, playlist_id)
        if cached:
            response = await send_file(io.BytesIO(cached["bytes"]), mimetype=cached["mime"])
            response.headers["Cache-Control"] = "public, max-age=300"
            response.headers["X-Playlist-Cover-Source"] = "local-cache"
            return response
    except Exception as exc:
        logging.debug("Playlist local cover cache read failed: %s", exc)

    try:
        from routes.navidrome import get_navidrome_client

        client = get_navidrome_client()
        if client:
            if not cover_id:
                resolved = await asyncio.to_thread(
                    _resolve_navidrome_playlist_for_art, source, playlist_id, file_path, name
                )
                cover_id = str((resolved or {}).get("coverArt") or "").strip()
            if cover_id:
                data = await asyncio.to_thread(client.get_cover_art_bytes, cover_id, 300)
                if data:
                    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                    response = await send_file(io.BytesIO(data), mimetype=mime)
                    # Short cache: a regenerated cover must appear promptly, but
                    # a list of 60 playlists should not re-fetch on every paint.
                    response.headers["Cache-Control"] = "public, max-age=300"
                    return response
    except Exception as exc:
        logging.debug("Playlist art fetch failed: %s", exc)

    placeholder = get_album_art_placeholder_svg(size=300)
    placeholder.headers["Cache-Control"] = "no-store"
    return placeholder


def _genre_from_playlist_name(name: str) -> str:
    """``"Metalcore - Top Tracks"`` → ``"Metalcore"``.

    The template is configurable, so the affixes are read from config rather
    than hard-coded; when the name does not match the template the whole name is
    the genre — the AI is art-directing THIS playlist, and a name it was never
    briefed on is still a better brief than an empty one.
    """
    raw = str(name or "").strip()
    if not raw:
        return ""
    try:
        from helpers.config_helpers import get_playlists_config

        template = str(
            (get_playlists_config() or {}).get("genre_playlist_name_template")
            or "{genre} - Top Tracks"
        )
    except Exception:
        template = "{genre} - Top Tracks"

    if "{genre}" in template:
        prefix, _, suffix = template.partition("{genre}")
        prefix, suffix = prefix.strip(), suffix.strip()
        if prefix and raw.startswith(prefix):
            raw = raw[len(prefix):].strip()
        if suffix and raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
    return raw or str(name or "").strip()


@playlists_bp.route("/api/playlist/upload-cover", methods=["POST"])
async def api_playlist_upload_cover():
    """Upload a custom cover for one playlist, cached locally on the server."""
    from services.playlists.playlist_cover_cache import save_playlist_cover

    form = await request.form
    files = await request.files
    name = str(form.get("name") or "").strip()
    playlist_id = str(form.get("id") or "").strip()
    source = str(form.get("source") or "").strip()
    file_path = str(form.get("file_path") or "").strip()
    image_file = files.get("image") or files.get("file")

    if not name:
        return jsonify({"ok": False, "error": "Playlist name is required"}), 400
    if not image_file or not image_file.filename:
        return jsonify({"ok": False, "error": "No image file provided"}), 400
    mime_type = image_file.mimetype or "image/jpeg"
    if not str(mime_type).lower().startswith("image/"):
        return jsonify({"ok": False, "error": "Uploaded file must be an image"}), 400
    image_data = image_file.read()
    if not image_data:
        return jsonify({"ok": False, "error": "Uploaded image is empty"}), 400

    saved = save_playlist_cover(name, image_data, mime_type, playlist_id=playlist_id)
    if not saved.get("ok"):
        return jsonify({"ok": False, "error": saved.get("error") or "Could not save cover art"}), 400

    navidrome_synced = False
    navidrome_error = ""
    try:
        from routes.navidrome import get_navidrome_client

        client = get_navidrome_client()
        if client:
            resolved_id = ""
            if source == "navidrome" and playlist_id:
                resolved_id = playlist_id
            else:
                resolved = await asyncio.to_thread(
                    _resolve_navidrome_playlist_for_art,
                    source, playlist_id, file_path, name,
                )
                resolved_id = str((resolved or {}).get("id") or "").strip()
            if resolved_id:
                upload = getattr(client, "upload_playlist_cover", None)
                if callable(upload):
                    try:
                        ok, reason = await asyncio.to_thread(
                            upload, resolved_id, image_data, saved["mime"], timeout=10
                        )
                    except TypeError:
                        ok, reason = await asyncio.to_thread(
                            upload, resolved_id, image_data, saved["mime"]
                        )
                    navidrome_synced = bool(ok)
                    navidrome_error = "" if navidrome_synced else str(reason or "upload rejected")
    except Exception as exc:
        navidrome_error = str(exc)
        logging.debug("Playlist manual cover Navidrome sync failed: %s", exc)

    cache_bust = int(time.time() * 1000)
    return jsonify({
        "ok": True,
        "cache_bust": cache_bust,
        "cover_url": f"{_playlist_cover_url(source, playlist_id, file_path or None, name)}&_cb={cache_bust}",
        "navidrome_synced": navidrome_synced,
        "navidrome_error": navidrome_error,
    })


@playlists_bp.route("/api/playlist/regenerate-cover", methods=["POST"])
async def api_playlist_regenerate_cover():
    """Regenerate a playlist's cover with Gemini, on demand.

    Gated on BOTH the Gemini integration and the cover toggle — the same gate
    the scan uses — so the button can only appear where it can actually work.
    """
    data = (await request.get_json(silent=True)) or {}
    name = str(data.get("name") or "").strip()
    playlist_id = str(data.get("id") or "").strip()

    if not name:
        return jsonify({"ok": False, "error": "Playlist name is required"}), 400

    if not _ai_cover_available():
        return jsonify({
            "ok": False,
            "error": (
                "AI cover art is not configured. Enable the Gemini integration "
                "and add an API key on the Config page."
            ),
        }), 400

    from routes.navidrome import get_navidrome_client

    client = get_navidrome_client()
    if not client:
        return jsonify({"ok": False, "error": "Navidrome is not configured"}), 400

    genre = _genre_from_playlist_name(name)

    def _run() -> dict:
        from services.playlists.genre_cover_service import generate_genre_cover

        return generate_genre_cover(
            genre,
            name,
            client,
            regenerate=True,
            playlist_id=playlist_id or None,
        )

    try:
        result = await asyncio.to_thread(_run)
    except Exception as exc:
        logging.error("Cover regeneration failed: %s", exc, exc_info=True)
        return jsonify({"ok": False, "error": str(exc)}), 500

    if not result.get("ok"):
        return jsonify({
            "ok": False,
            "status": result.get("status"),
            "error": result.get("reason") or "Cover generation failed",
        }), 400

    # The stored cover changes but the thumbnail URL does not, so the browser
    # would keep its cached copy — ``cache_bust`` lets the client force a refetch.
    return jsonify({
        "ok": True,
        "status": result.get("status"),
        "playlist_id": result.get("playlist_id") or playlist_id,
        "cache_bust": int(time.time()),
    })


@playlists_bp.route("/api/playlists/regenerate", methods=["POST"])
async def api_playlists_regenerate():
    """Rebuild ONE Popularr-managed playlist from the current library data.

    Ownership is proven server-side (playlist index, then naming rules), so
    this can never overwrite a playlist the user made themselves. The rebuild
    runs in a worker thread — it queries the library and syncs Navidrome, and
    both would otherwise block the event loop.
    """
    data = (await request.get_json(silent=True)) or {}
    name = str(data.get("name") or "").strip()

    if not name:
        return jsonify({"ok": False, "error": "Playlist name is required"}), 400

    # Ownership is resolved HERE, never taken from the request: a client-supplied
    # type could otherwise be used to point a builder at a name it does not own.
    managed_type = _managed_type_for(name, _managed_type_lookup())
    if not managed_type:
        return jsonify({
            "ok": False,
            "error": "This playlist is not generated by Popularr",
        }), 400

    try:
        from services.popularity.stages.finalise_stage import (
            regenerate_managed_playlist,
        )

        result = await asyncio.to_thread(
            regenerate_managed_playlist, name, managed_type
        )
    except Exception as exc:
        logging.error("Playlist regeneration failed: %s", exc, exc_info=True)
        return jsonify({"ok": False, "error": str(exc)}), 500

    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(result)


def _find_playlist_entry(playlist_id: str) -> dict | None:
    """Look up a file-backed playlist entry by its ``file::<name>`` id."""
    from services.playlists.playlist_service import list_nsp_playlists
    return next(
        (p for p in list_nsp_playlists() if str(p.get("id")) == str(playlist_id)),
        None,
    )


@playlists_bp.route("/api/playlists/add-track", methods=["POST"])
async def api_playlists_add_track():
    """Add one library track to a file-backed playlist (.nsp/.m3u).

    Payload: ``{track_id, playlist_id?}`` (existing playlist) or
    ``{track_id, new_name}`` (creates a new .nsp playlist, or appends when a
    playlist with that name already exists).  Rule-based playlists are
    rejected — they resolve their entries dynamically and cannot be edited.
    """
    try:
        from db.engine import db_session
        from sqlalchemy import text

        data = (await request.get_json(silent=True)) or {}
        track_id = str(data.get("track_id") or "").strip()
        if not track_id:
            return jsonify({"error": "Missing track_id"}), 400

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT CAST(id AS TEXT) AS id, title, artist, album, file_path, duration "
                    "FROM tracks WHERE CAST(id AS TEXT) = :id"
                ),
                {"id": track_id},
            ).fetchone()
        if not row:
            return jsonify({"error": "Track not found"}), 404
        mapping = row._mapping
        track = {
            "id": str(mapping.get("id") or ""),
            "title": str(mapping.get("title") or ""),
            "artist": str(mapping.get("artist") or ""),
            "album": str(mapping.get("album") or ""),
            "file_path": str(mapping.get("file_path") or ""),
            "duration": 0,
        }
        try:
            track["duration"] = max(0, int(float(mapping.get("duration") or 0) or 0))
        except (TypeError, ValueError):
            track["duration"] = 0

        new_name = str(data.get("new_name") or "").strip()
        playlist_id = str(data.get("playlist_id") or "").strip()

        from services.playlists.playlist_service import (
            create_nsp_file,
            playlist_path,
        )

        entry = None
        if playlist_id:
            entry = _find_playlist_entry(playlist_id)
            if not entry:
                return jsonify({"error": "Playlist not found"}), 404
        elif new_name:
            existing = [
                p for p in _all_entries()
                if str(p.get("name") or "").strip().lower() == new_name.lower()
            ]
            entry = existing[0] if existing else None

        if entry:
            target_name = str(entry.get("name") or "")
            path = str(entry.get("file_path") or "")

            # Defense-in-depth: the entry lookup normally returns paths from
            # the Playlists dir; reject anything outside it anyway.
            from services.playlists.playlist_service import is_safe_playlist_path
            if not is_safe_playlist_path(path):
                return jsonify({"error": "Invalid playlist file path"}), 400

            # ── .m3u: append one #EXTINF block ────────────────────────────
            if entry.get("kind") == "m3u":
                if not track["file_path"]:
                    return jsonify({"error": "Track has no audio file on disk"}), 400
                with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                    lines = [line.rstrip("\n") for line in handle]
                existing_paths = {
                    line.strip() for line in lines
                    if line.strip() and not line.startswith("#")
                }
                added = track["file_path"].strip() not in existing_paths
                if added:
                    lines.append(f"#EXTINF:{track['duration']},{track['artist']} - {track['title']}")
                    lines.append(track["file_path"])
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write("\n".join(lines) + "\n")
                return jsonify({"success": True, "playlist": target_name, "added": added})

            # ── .nsp: append id + embedded display entry ──────────────────
            with open(path, "r", encoding="utf-8") as handle:
                nsp_data = _json.load(handle)
            if not isinstance(nsp_data, dict):
                return jsonify({"error": "Playlist file is not valid JSON"}), 500
            if nsp_data.get("rules"):
                return jsonify({"error": "Cannot add tracks to a rule-based playlist"}), 400
        else:
            # ── Create-new: fresh .nsp holding this single track ──────────
            if not new_name:
                return jsonify({"error": "Provide playlist_id or new_name"}), 400
            target_name = new_name
            nsp_data = {"name": new_name, "comment": "", "trackIds": [], "tracks": []}
            path = playlist_path(new_name)

        track_ids = [str(t) for t in (nsp_data.get("trackIds") or [])]
        embedded = nsp_data.get("tracks") or []
        if not isinstance(embedded, list):
            embedded = []
        added = track["id"] not in track_ids
        if added:
            track_ids.append(track["id"])
            nsp_data["trackIds"] = track_ids
            if not any(
                isinstance(e, dict) and str(e.get("id")) == track["id"] for e in embedded
            ):
                embedded.append({
                    "id": track["id"],
                    "title": track["title"],
                    "artist": track["artist"],
                    "album": track["album"],
                    "rating": 0,
                })
            nsp_data["tracks"] = embedded
            if entry:
                # Write back to the existing file — its embedded ``name`` may
                # differ from the sanitized file name, so never re-derive it.
                with open(path, "w", encoding="utf-8") as handle:
                    _json.dump(nsp_data, handle, indent=2, ensure_ascii=False)
            elif not create_nsp_file(target_name, nsp_data):
                return jsonify({"error": "Failed to write playlist file"}), 500

        return jsonify({
            "success": True,
            "playlist": target_name,
            "added": added,
            "track_count": len(track_ids),
        })
    except Exception as exc:
        logging.error("Playlist add-track error: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


def _all_entries() -> list[dict]:
    """Every file-backed playlist entry (used for create-new name matching)."""
    from services.playlists.playlist_service import list_nsp_playlists
    return list_nsp_playlists()


# -----------------------------------------------------------------------------
# PLAYLIST EXPORT (zip + progress)
# -----------------------------------------------------------------------------

def _csv_duration_fields(value: Any) -> tuple[str, str]:
    try:
        seconds = max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return "", ""
    if not seconds:
        return "", ""
    return f"{seconds // 60}:{seconds % 60:02d}", str(seconds)


def _normalise_export_track(track: Any) -> dict[str, Any] | None:
    if not isinstance(track, dict):
        return None
    rating = track.get("rating")
    if rating is None:
        rating = track.get("userRating")
    return {
        "id": str(track.get("id") or ""),
        "title": str(track.get("title") or track.get("name") or ""),
        "artist": str(track.get("artist") or ""),
        "album": str(track.get("album") or ""),
        "duration": track.get("duration"),
        "rating": rating,
    }


def _collect_playlist_export_entries(
    file_playlists: list[dict[str, Any]],
    nav_playlists: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The same file-wins merged inventory as ``/api/playlists/all``."""
    file_names = {
        str(entry.get("name") or "").strip().lower(): entry
        for entry in file_playlists
    }
    merged: list[dict[str, Any]] = []
    for entry in file_playlists:
        is_m3u = entry.get("kind") == "m3u"
        merged.append({
            "id": f"file::{entry.get('file_name') or ''}",
            "source": "file",
            "type": "regular" if is_m3u else "smart",
            "name": str(entry.get("name") or ""),
            "file_name": entry.get("file_name"),
            "file_path": entry.get("file_path"),
            "comment": entry.get("comment") or "",
            "track_count": entry.get("track_count") or 0,
            "rule_based": bool(entry.get("rule_based")),
            "kind": entry.get("kind", "nsp"),
        })
    for nav in nav_playlists:
        name = str(nav.get("name") or "").strip()
        if not name or name.strip().lower() in file_names:
            continue
        nav_type = nav.get("type")
        if nav_type not in ("smart", "regular"):
            from api_clients.navidrome import NavidromeClient

            nav_type = "smart" if NavidromeClient._is_smart_playlist(nav) else "regular"
        merged.append({
            "id": str(nav.get("id") or ""),
            "source": "navidrome",
            "type": nav_type,
            "name": name,
            "file_name": None,
            "file_path": None,
            "comment": str(nav.get("comment") or ""),
            "track_count": int(nav.get("songCount") or 0) or len(nav.get("entry") or []),
            "rule_based": bool(nav.get("criteria")),
            "kind": "navidrome",
        })
    merged.sort(key=lambda item: (item.get("type") != "smart", item.get("name", "").lower()))
    return merged


def _tracks_for_playlist_export(
    entry: dict[str, Any],
    client: Any,
    nav_by_name: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    from services.playlists.playlist_service import (
        is_safe_playlist_path,
        read_m3u_file,
        read_nsp_playlist,
    )

    tracks: list[dict[str, Any]] = []
    error = ""
    try:
        if entry.get("source") == "file":
            file_path = str(entry.get("file_path") or "")
            if not file_path or not _os.path.exists(file_path):
                return [], "Playlist file not found"
            if not is_safe_playlist_path(file_path):
                return [], "Invalid playlist file path"
            if file_path.lower().endswith((".m3u", ".m3u8")):
                tracks = read_m3u_file(file_path)
            else:
                playlist = read_nsp_playlist(file_path) or {}
                tracks = playlist.get("_tracks") or []
                if not tracks and client:
                    nav = nav_by_name.get(str(entry.get("name") or "").strip().lower())
                    if nav and nav.get("id"):
                        detail = client.fetch_playlist(str(nav.get("id"))) or {}
                        tracks = detail.get("tracks") or []
        elif entry.get("source") == "navidrome":
            if not client:
                return [], "Navidrome is not configured"
            detail = client.fetch_playlist(str(entry.get("id") or "")) or {}
            if not detail:
                return [], "Could not fetch playlist from Navidrome"
            tracks = detail.get("tracks") or []
        else:
            return [], "Unknown playlist source"
    except Exception as exc:
        return [], str(exc)

    normalised = [
        item for item in (_normalise_export_track(track) for track in tracks)
        if item is not None
    ]
    return normalised, error


def _build_playlists_csv(
    entries: list[dict[str, Any]],
    client: Any = None,
) -> tuple[bytes, dict[str, int]]:
    """Build one CSV row per track (or one metadata row for an empty playlist)."""
    import csv
    import io

    columns = [
        "Playlist", "Playlist Type", "Playlist Source", "Rule Based",
        "Playlist Track Count", "Position", "Title", "Artist", "Album",
        "Duration", "Duration (seconds)", "Rating", "Track ID", "Fetch Error",
    ]
    nav_by_name = {
        str(entry.get("name") or "").strip().lower(): entry
        for entry in entries
        if entry.get("source") == "navidrome"
    }
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(columns)

    playlist_count = 0
    track_row_count = 0
    error_count = 0
    for entry in entries:
        playlist_count += 1
        tracks, error = _tracks_for_playlist_export(entry, client, nav_by_name)
        if error:
            error_count += 1
        base = [
            str(entry.get("name") or ""),
            "smart" if entry.get("type") == "smart" else "regular",
            str(entry.get("source") or ""),
            "true" if entry.get("rule_based") else "false",
            str(len(tracks) if tracks else (entry.get("track_count") or 0)),
        ]
        if not tracks:
            writer.writerow(base + ["", "", "", "", "", "", "", "", "", error])
            continue
        for index, track in enumerate(tracks, start=1):
            duration_text, seconds_text = _csv_duration_fields(track.get("duration"))
            rating = track.get("rating")
            writer.writerow(base + [
                str(index),
                str(track.get("title") or ""),
                str(track.get("artist") or ""),
                str(track.get("album") or ""),
                duration_text,
                seconds_text,
                "" if rating is None else str(rating),
                str(track.get("id") or ""),
                error,
            ])
            track_row_count += 1

    payload = ("\ufeff" + output.getvalue()).encode("utf-8")
    return payload, {
        "playlists": playlist_count,
        "tracks": track_row_count,
        "errors": error_count,
    }


def _build_all_playlists_csv(source_filter: str = "all") -> tuple[bytes, dict[str, int]]:
    from routes.navidrome import get_navidrome_client
    from services.playlists.playlist_service import list_nsp_playlists

    wanted = source_filter if source_filter in ("file", "navidrome") else "all"
    client = get_navidrome_client()
    file_playlists = list_nsp_playlists() if wanted in ("all", "file") else []
    nav_playlists: list[dict[str, Any]] = []
    if client:
        try:
            nav_playlists = client.fetch_all_playlists() or []
        except Exception as exc:
            logging.warning("Playlist CSV export could not list Navidrome playlists: %s", exc)
    merged = _collect_playlist_export_entries(
        file_playlists,
        nav_playlists if wanted in ("all", "navidrome") else [],
    )
    if wanted != "all":
        merged = [entry for entry in merged if entry.get("source") == wanted]
    return _build_playlists_csv(merged, client)


@playlists_bp.route("/api/playlists/export/csv", methods=["GET"])
async def api_playlists_export_all_csv():
    """Download every playlist and its tracks as a single CSV file."""
    try:
        source_filter = str(request.args.get("source") or "all").strip().lower()
        payload, stats = await asyncio.to_thread(
            _build_all_playlists_csv, source_filter
        )
        stamp = _datetime.now().strftime("%Y%m%d-%H%M%S")
        response = await send_file(
            io.BytesIO(payload),
            mimetype="text/csv",
            as_attachment=True,
            attachment_filename=f"popularr-playlists-{stamp}.csv",
        )
        response.headers["X-Playlist-Count"] = str(stats["playlists"])
        response.headers["X-Track-Row-Count"] = str(stats["tracks"])
        response.headers["X-Export-Error-Count"] = str(stats["errors"])
        return response
    except Exception as exc:
        logging.error("Playlist CSV export error: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


@playlists_bp.route("/api/playlists/export", methods=["POST"])
async def api_playlists_export():
    """Start a background job that zips a playlist's local audio files."""
    try:
        data = (await request.get_json(silent=True)) or {}
        meta, tracks = _fetch_playlist_tracks(
            str(data.get("source") or ""),
            str(data.get("id") or ""),
            str(data.get("file_path") or ""),
        )
        if not tracks:
            return jsonify({"error": "Playlist has no tracks to export"}), 400

        from services.playlists.playlist_export_service import create_export_job
        job = create_export_job(str(meta.get("name") or "Playlist"), tracks)
        return jsonify({
            "job_id": job["id"],
            "status": job["status"],
            "total": job["total"],
            "skipped": len(job["skipped"]),
            "error": job["error"],
        })
    except _PlaylistTracksError as exc:
        return jsonify({"error": exc.message}), exc.status
    except Exception as exc:
        logging.error("Playlist export error: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


@playlists_bp.route("/api/playlists/export/status/<job_id>")
def api_playlists_export_status(job_id: str):
    """Poll progress for a running export job."""
    from services.playlists.playlist_export_service import get_export_job
    job = get_export_job(str(job_id))
    if not job:
        return jsonify({"error": "Export job not found"}), 404
    return jsonify(job)


@playlists_bp.route("/api/playlists/export/download/<job_id>")
async def api_playlists_export_download(job_id: str):
    """Serve the finished ZIP archive for a completed export job."""
    from services.playlists.playlist_export_service import get_export_job
    job = get_export_job(str(job_id))
    if not job or job.get("status") != "done" or not job.get("zip_path"):
        return jsonify({"error": "Export not ready"}), 404
    # Attachment filename comes from the path basename (the playlist name).
    return await send_file(job["zip_path"], as_attachment=True)


@playlists_bp.route("/api/playlists/rename", methods=["POST"])
async def api_playlists_rename():
    """Rename a playlist.

    File-backed smart playlists also rename the .nsp file on disk
    (``file_name``); Navidrome playlists are renamed via the Subsonic API.
    """
    try:
        data = (await request.get_json(silent=True)) or {}
        source = str(data.get("source") or "")
        name = str(data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Playlist name is required"}), 400

        if source == "file":
            from services.playlists.playlist_service import rename_nsp_playlist, is_safe_playlist_path
            file_path = str(data.get("file_path") or "")
            if not file_path or not _os.path.exists(file_path):
                return jsonify({"error": "Playlist file not found"}), 404
            # Path-traversal guard: only files inside the Playlists directory
            # may be renamed — never arbitrary paths on disk.
            if not is_safe_playlist_path(file_path):
                return jsonify({"error": "Invalid playlist file path"}), 400
            # Generated .m3u playlists are renamed as plain text files.
            if str(file_path).lower().endswith((".m3u", ".m3u8")):
                from services.playlists.playlist_service import sanitize_playlist_name
                new_file_name = str(data.get("file_name") or name or "").strip()
                base = sanitize_playlist_name(new_file_name or name)
                new_path = _os.path.join(_os.path.dirname(file_path), f"{base}.m3u")
                if new_path != file_path:
                    _os.rename(file_path, new_path)
                return jsonify({"success": True, "file_path": new_path})
            try:
                result = rename_nsp_playlist(file_path, name, data.get("file_name"))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            except Exception as exc:
                logging.error("Failed to rename playlist file: %s", exc, exc_info=True)
                return jsonify({"error": f"Rename failed: {exc}"}), 500
            return jsonify({"success": True, **result})

        if source == "navidrome":
            from routes.navidrome import get_navidrome_client
            client = get_navidrome_client()
            if not client:
                return jsonify({"error": "Navidrome not configured"}), 400
            playlist_id = str(data.get("id") or "")
            if not playlist_id:
                return jsonify({"error": "Missing playlist id"}), 400
            if client.rename_playlist(playlist_id, name):
                return jsonify({"success": True})
            return jsonify({"error": "Navidrome rejected the rename"}), 500

        return jsonify({"error": "Unknown playlist source"}), 400
    except Exception as exc:
        logging.error("Failed to rename playlist: %s", exc, exc_info=True)
        return jsonify({"error": f"Rename failed: {exc}"}), 500


@playlists_bp.route("/api/playlists/delete", methods=["POST"])
async def api_playlists_delete():
    """Delete a playlist.

    ``source == "file"`` removes the .nsp/.m3u file from the Playlists
    directory (path-validated so arbitrary files can never be deleted);
    ``source == "navidrome"`` deletes the playlist via the Subsonic API.
    """
    try:
        data = (await request.get_json(silent=True)) or {}
        source = str(data.get("source") or "")

        if source == "file":
            from services.playlists.playlist_service import _playlists_dir
            file_path = str(data.get("file_path") or "")
            if not file_path:
                return jsonify({"error": "Missing playlist file path"}), 400
            abs_path = _os.path.abspath(file_path)
            root = _os.path.abspath(_playlists_dir())
            if not abs_path.startswith(root + _os.sep) or not _os.path.isfile(abs_path):
                return jsonify({"error": "Invalid playlist file path"}), 400
            _os.remove(abs_path)
            return jsonify({"success": True, "file_path": abs_path})

        if source == "navidrome":
            from routes.navidrome import get_navidrome_client
            client = get_navidrome_client()
            if not client:
                return jsonify({"error": "Navidrome not configured"}), 400
            playlist_id = str(data.get("id") or "")
            if not playlist_id:
                return jsonify({"error": "Missing playlist id"}), 400
            if client.delete_playlist(playlist_id):
                return jsonify({"success": True})
            return jsonify({"error": "Navidrome rejected the delete"}), 500

        return jsonify({"error": "Unknown playlist source"}), 400
    except Exception as exc:
        logging.error("Failed to delete playlist: %s", exc, exc_info=True)
        return jsonify({"error": f"Delete failed: {exc}"}), 500


@playlists_bp.route("/api/playlists/rebuild-all", methods=["POST"])
async def api_playlists_rebuild_all():
    """Trigger the GLOBAL playlist reconciliation in the background.

    This is the manual equivalent of the daily ``playlist_maintenance`` job:
    every managed playlist (genre, decade, New Music, curated, favourites) is
    rebuilt, genuine genre orphans are swept and the playlist index is
    reconciled. Normal artist/album finalisation does NOT run this.
    """

    def _run() -> None:
        try:
            from services.popularity.stages.finalise_stage import (
                run_global_playlist_rebuild,
            )

            run_global_playlist_rebuild(reason="manual rebuild-all")
        except Exception as exc:
            logging.error("Manual playlist rebuild failed: %s", exc, exc_info=True)

    thread = threading.Thread(
        target=_run, name="playlist-rebuild-all", daemon=True
    )
    thread.start()
    return jsonify({"accepted": True, "message": "Global playlist rebuild started"}), 202


# =============================================================================
# MANUAL PLAYLIST RULES
# =============================================================================

def _manual_rule_service():
    from services.playlists import manual_playlist_service

    return manual_playlist_service


@playlists_bp.route("/api/playlist-rules/options", methods=["GET"])
def api_playlist_rules_options():
    try:
        service = _manual_rule_service()
        # Backfilling tracks is an explicit action (Fill Countries) so loading
        # the rule modal never waits on a large multi-table update.
        return jsonify(service.get_rule_options())
    except Exception as exc:
        logging.error("Playlist rule options failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


@playlists_bp.route("/api/playlist-rules", methods=["GET"])
def api_playlist_rules_list():
    try:
        return jsonify({"rules": _manual_rule_service().list_rules()})
    except Exception as exc:
        logging.error("Playlist rules list failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc), "rules": []}), 500


@playlists_bp.route("/api/playlist-rules/save", methods=["POST"])
async def api_playlist_rules_save():
    try:
        data = (await request.get_json(silent=True)) or {}
        rule = await asyncio.to_thread(_manual_rule_service().save_rule, data)
        return jsonify({"success": True, "rule": rule})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logging.error("Playlist rule save failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlist-rules/delete", methods=["POST"])
async def api_playlist_rules_delete():
    try:
        data = (await request.get_json(silent=True)) or {}
        rule_id = str(data.get("id") or "").strip()
        if not rule_id:
            return jsonify({"success": False, "error": "Rule id is required"}), 400
        deleted = await asyncio.to_thread(_manual_rule_service().delete_rule, rule_id)
        if not deleted:
            return jsonify({"success": False, "error": "Rule not found"}), 404
        return jsonify({"success": True})
    except Exception as exc:
        logging.error("Playlist rule delete failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlist-rules/run", methods=["POST"])
async def api_playlist_rules_run():
    try:
        data = (await request.get_json(silent=True)) or {}
        rule_id = str(data.get("id") or "").strip()
        service = _manual_rule_service()
        rule = await asyncio.to_thread(service.get_rule, rule_id) if rule_id else None
        if not rule:
            return jsonify({"success": False, "error": "Rule not found"}), 404
        if data.get("sync", True):
            from routes.navidrome import get_navidrome_client

            client = get_navidrome_client()
            result = await asyncio.to_thread(service.sync_rule_playlist, rule, client)
        else:
            tracks = await asyncio.to_thread(service.generate_rule_tracks, rule)
            result = {
                "id": rule_id,
                "name": rule.get("name"),
                "track_count": len(tracks),
                "tracks": tracks,
                "success": True,
                "preview_only": True,
            }
        result["tracks"] = list(result.get("tracks") or [])[:50]
        return jsonify(result)
    except Exception as exc:
        logging.error("Playlist rule run failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlist-rules/resync-all", methods=["POST"])
async def api_playlist_rules_resync_all():
    try:
        from routes.navidrome import get_navidrome_client

        client = get_navidrome_client()
        if not client:
            return jsonify({
                "success": False,
                "error": "Navidrome is not configured",
            }), 400
        service = _manual_rule_service()
        result = await asyncio.to_thread(service.resync_all_rules, client)
        return jsonify(result)
    except Exception as exc:
        logging.error("Playlist rules resync failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@playlists_bp.route("/api/playlist-rules/backfill-countries", methods=["POST"])
async def api_playlist_rules_backfill_countries():
    try:
        data = (await request.get_json(silent=True)) or {}
        service = _manual_rule_service()
        result = await asyncio.to_thread(
            service.backfill_track_artist_countries,
            fetch_missing=bool(data.get("fetch_missing", False)),
            limit=int(data.get("limit") or 50),
        )
        return jsonify(result)
    except Exception as exc:
        logging.error("Playlist country backfill failed: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500