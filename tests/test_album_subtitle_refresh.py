"""Album release-group disambiguation ("Gold Album") save/refresh contract."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from services.albums.album_save_contract import AlbumSaveInput
from services.albums.album_save_coordinator import (
    AlbumSaveCoordinator,
    AlbumSaveCoordinatorHooks,
)
from services.albums.album_save_file_phase import AlbumFilePhaseResult
from services.albums.album_save_service import (
    AlbumSaveContext,
    AlbumSaveHooks,
    AlbumSaveService,
    run_album_db_phase,
)
from services.albums.album_save_contract import AlbumSaveResult


def _track(tid="t1", **over):
    row = {
        "id": tid, "title": "Song", "artist": "Weezer",
        "album": "Weezer", "album_artist": "Weezer",
        "file_path": f"/music/Weezer/Weezer/{tid}.flac",
        "musicbrainz_album_mbid": "rel-gold",
        "musicbrainz_releasegroupid": "rg-gold",
        "release_group_disambiguation": "Weezer (deluxe edition)",
        "albumversion": "Weezer (deluxe edition)",
    }
    row.update(over)
    return row


def _cfg_context(**over):
    base = {
        "tracks": [_track()],
        "artist_name": "Weezer",
        "album_name": "Weezer",
        "album_mbid": "rel-gold",
        "album_rg_mbid": "rg-gold",
        "form_fields": frozenset({"album_release_group_disambiguation"}),
        "release_group_disambiguation": "Gold Album",
    }
    base.update(over)
    return AlbumSaveContext(**base)


def test_contract_parses_hidden_subtitle_field():
    parsed = AlbumSaveInput.from_form({
        "album_release_group_disambiguation": "Gold Album",
    })
    assert parsed.release_group_disambiguation == "Gold Album"


def test_save_writes_subtitle_and_clears_stale_albumversion(monkeypatch):
    payloads: list[dict] = []

    def _write(rows):
        payloads.extend(dict(row) for row in rows)
        return True

    # Neutralise collaborators that would touch the database.
    monkeypatch.setattr(
        "services.albums.album_save_service.persist_album_track_payloads",
        lambda rows, write_bulk=None: (write_bulk(rows) and len(rows), 0),
    )
    monkeypatch.setattr(
        "services.metadata.album_service.apply_album_wide_ids",
        lambda **kwargs: {"rows_updated": 0, "files_updated": 0},
    )
    service = AlbumSaveService(AlbumSaveHooks(
        upsert_tracks_bulk=_write,
        track_carries_live_state=lambda _t: False,
        revert_track_live_state=lambda _t: False,
    ))
    service.apply(_cfg_context())

    assert payloads
    assert payloads[0]["release_group_disambiguation"] == "Gold Album"
    assert payloads[0]["albumversion"] is None


def test_clearing_subtitle_clears_stale_subtitle_and_albumversion(monkeypatch):
    payloads: list[dict] = []

    def _write(rows):
        payloads.extend(dict(row) for row in rows)
        return True

    monkeypatch.setattr(
        "services.albums.album_save_service.persist_album_track_payloads",
        lambda rows, write_bulk=None: (write_bulk(rows) and len(rows), 0),
    )
    monkeypatch.setattr(
        "services.metadata.album_service.apply_album_wide_ids",
        lambda **kwargs: {"rows_updated": 0, "files_updated": 0},
    )
    service = AlbumSaveService(AlbumSaveHooks(
        upsert_tracks_bulk=_write,
        track_carries_live_state=lambda _t: False,
        revert_track_live_state=lambda _t: False,
    ))
    service.apply(_cfg_context(release_group_disambiguation=""))

    assert payloads[0]["release_group_disambiguation"] is None
    assert payloads[0]["albumversion"] is None


class _CoordinatorPhases:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []

    def backfill(self, album_mbid, album_type, release_values):
        self.calls.append(("backfill", (album_mbid, album_type, release_values)))
        return {
            "albumartist_mbid": "",
            "albumtype": album_type,
            "albumstatus": "",
            "releasecountry": "",
            "originalyear": "",
            "release_group_mbid": "rg-gold",
            "release_group_disambiguation": "Gold Album",
            "track_map": {},
        }

    def db_phase(self, context, hooks):
        self.calls.append(("db", context))
        return AlbumSaveResult(updated_count=1)

    async def file_phase(self, context, *, hooks=None):
        self.calls.append(("file", context))
        return AlbumFilePhaseResult()


async def test_coordinator_refreshes_missing_or_stale_disambiguation():
    phases = _CoordinatorPhases()
    context = _cfg_context(
        tracks=[_track(release_group_disambiguation="")],
        release_group_disambiguation="",
    )
    await AlbumSaveCoordinator(AlbumSaveCoordinatorHooks(
        fetch_mb_backfill=phases.backfill,
        run_db_phase=phases.db_phase,
        run_file_phase=phases.file_phase,
    )).save(context)

    assert phases.calls[0][0] == "backfill"
    db_context = phases.calls[1][1]
    assert db_context.mb_release_group_disambiguation == "Gold Album"


async def test_coordinator_refreshes_duplicated_base_subtitle():
    phases = _CoordinatorPhases()
    context = _cfg_context(
        tracks=[_track(
            release_group_disambiguation="Weezer (deluxe edition)",
            albumversion="Weezer (deluxe edition)",
        )],
        release_group_disambiguation="Weezer (deluxe edition)",
    )
    await AlbumSaveCoordinator(AlbumSaveCoordinatorHooks(
        fetch_mb_backfill=phases.backfill,
        run_db_phase=phases.db_phase,
        run_file_phase=phases.file_phase,
    )).save(context)

    assert phases.calls[0][0] == "backfill"
    db_context = phases.calls[1][1]
    assert db_context.mb_release_group_disambiguation == "Gold Album"


class TestMetadataProposalSubtitle:
    def test_proposes_release_group_disambiguation(self, monkeypatch):
        from services.metadata import metadata_proposal_service as mps

        monkeypatch.setattr(
            mps,
            "_load_local_tracks",
            lambda *a, **k: [_track()],
        )
        monkeypatch.setattr(
            mps,
            "_album_level_proposals",
            mps._album_level_proposals,
        )
        meta = {
            "release_group_title": "Weezer",
            "release_group_disambiguation": "Gold Album",
            "release_title": "Weezer",
            "specific_release_title": "Weezer",
            "artist": "Weezer",
            "release_group_mbid": "rg-gold",
            "release_mbid": "rel-gold",
        }
        proposals = mps._album_level_proposals([_track()], meta)
        by_field = {p["field"]: p for p in proposals}
        change = by_field["album_release_group_disambiguation"]
        assert change["current"] == "Weezer (deluxe edition)"
        assert change["proposed"] == "Gold Album"
        assert by_field["album_title"]["current"] == "Weezer"
        assert by_field["album_title"]["proposed"] == "Weezer (Gold Album)", (
            "self-titled release groups need their disambiguation in the proposed "
            "Album Title so they do not collide in the artist+album bucket"
        )

    def test_proposes_clear_when_musicbrainz_has_no_subtitle(self):
        from services.metadata import metadata_proposal_service as mps

        meta = {
            "release_group_title": "Weezer",
            "release_group_disambiguation": "",
            "release_title": "Weezer",
            "specific_release_title": "Weezer",
            "artist": "Weezer",
            "release_group_mbid": "rg-gold",
            "release_mbid": "rel-gold",
        }
        proposals = mps._album_level_proposals([_track()], meta)
        by_field = {p["field"]: p for p in proposals}
        change = by_field["album_release_group_disambiguation"]
        assert change["proposed"] == ""
        assert change["clear"] is True


def test_album_level_values_include_disambiguated_title(monkeypatch):
    from services.metadata import metadata_proposal_service as mps
    from services.enrichment import musicbrainz_service as mbs

    monkeypatch.setattr(
        mbs,
        "fetch_musicbrainz_release_metadata",
        lambda rid: {
            "release_group_title": "Weezer",
            "release_group_disambiguation": "Gold Album",
            "release_title": "Weezer",
        },
    )
    values = mps.album_level_values_from_release("Weezer", "Weezer", "rel-gold")
    assert values["album_title"] == "Weezer (Gold Album)"


def test_save_writes_disambiguated_album_title_and_subtitle(monkeypatch):
    payloads: list[dict] = []

    def _write(rows):
        payloads.extend(dict(row) for row in rows)
        return True

    monkeypatch.setattr(
        "services.albums.album_save_service.persist_album_track_payloads",
        lambda rows, write_bulk=None: (write_bulk(rows) and len(rows), 0),
    )
    monkeypatch.setattr(
        "services.metadata.album_service.apply_album_wide_ids",
        lambda **kwargs: {"rows_updated": 0, "files_updated": 0},
    )
    service = AlbumSaveService(AlbumSaveHooks(
        upsert_tracks_bulk=_write,
        track_carries_live_state=lambda _t: False,
        revert_track_live_state=lambda _t: False,
    ))
    service.apply(_cfg_context(
        tracks=[_track("t1"), _track("t2")],
        new_title="Weezer (Gold Album)",
        release_group_disambiguation="Gold Album",
    ))

    assert len(payloads) == 2
    assert all(p["album"] == "Weezer (Gold Album)" for p in payloads)
    assert all(p["release_group_disambiguation"] == "Gold Album" for p in payloads)


def test_album_template_and_js_carry_group_disambiguation():
    root = Path(__file__).resolve().parent.parent
    template = (root / "test_site/templates/Pages/album_detail.html").read_text(
        encoding="utf-8"
    )
    assert 'name="album_release_group_disambiguation"' in template
    album_js = (root / "test_site/static/js/pages/album.js").read_text(
        encoding="utf-8"
    )
    assert "album_release_group_disambiguation" in album_js
    review_js = (
        root / "test_site/static/js/services/metadata-review.js"
    ).read_text(encoding="utf-8")
    assert "album_release_group_disambiguation" in review_js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_release_display_title_does_not_duplicate_disambiguation():
    root = Path(__file__).resolve().parent.parent
    dom_js = root / "test_site/static/js/utils/dom.js"
    program = f"""
    const fs = require('fs');
    const vm = require('vm');
    const context = {{ window: {{}} }};
    vm.runInNewContext(fs.readFileSync({json.dumps(str(dom_js))}, 'utf8'), context);
    const format = context.window.formatReleaseDisplayTitle;
    const cases = [
      ['Weezer (Teal Album)', 'Teal Album'],
      ['Weezer', 'Teal Album'],
      ['Weezer (Gold Album)', 'Gold Album'],
      ['Weezer', 'Weezer'],
      ['Weezer', ''],
      ['Weezer (teal album)', 'Teal Album'],
      ['Weezer (The Teal Album)', 'Teal Album'],
      ['Alive', 'Live'],
    ];
    console.log('RESULT ' + JSON.stringify(cases.map(([t, d]) => format(t, d))));
    """
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "probe.cjs"
        script.write_text(program, encoding="utf-8")
        proc = subprocess.run(
            [shutil.which("node"), str(script)],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            errors="replace",
        )
    lines = [
        line for line in (proc.stdout or "").splitlines()
        if line.startswith("RESULT ")
    ]
    assert lines, f"node failed:\n{proc.stdout}\n{proc.stderr}"
    assert json.loads(lines[-1][len("RESULT "):]) == [
        "Weezer (Teal Album)",
        "Weezer (Teal Album)",
        "Weezer (Gold Album)",
        "Weezer",
        "Weezer",
        "Weezer (teal album)",
        "Weezer (The Teal Album)",
        "Alive (Live)",
    ]

    for rel in (
        "test_site/static/js/services/musicbrainz-picker.js",
        "test_site/static/js/pages/missing-releases.js",
        "test_site/static/js/ui/search-flyout.js",
        "test_site/static/js/pages/album.js",
    ):
        source = (root / rel).read_text(encoding="utf-8")
        assert "formatReleaseDisplayTitle" in source, rel
