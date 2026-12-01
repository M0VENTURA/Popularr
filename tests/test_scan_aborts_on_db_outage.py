"""A database outage must end the artist, not walk every remaining album.

Reported: during a database restart the scan logged
``database unavailable (recovering from a restart)`` for every album — each one
failing to save — and kept advancing through the library. The bulk-persist
handler swallowed ``DatabaseUnavailable`` like any other per-album error, so the
artist pipeline's breaker-aware pause/abort never saw it.

The album loop now checks the breaker at every album boundary and re-raises a
persistence outage so the ARTIST (the retry unit) pauses or aborts.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "services" / "popularity" / "scan_stage_runner.py"


def _source() -> str:
    return SCANNER.read_text(encoding="utf-8")


class TestTheScanStopsOnADatabaseOutage:
    def test_the_album_boundary_checks_the_breaker(self) -> None:
        source = _source()
        loop_start = source.index("for album_index, album_row in enumerate(albums")
        boundary = source[loop_start:loop_start + 900]
        assert "is_db_outage_active()" in boundary, (
            "each album boundary must ask the breaker before doing more work"
        )
        assert "DatabaseUnavailable" in boundary

    def test_a_failed_bulk_persist_is_re_raised(self) -> None:
        source = _source()
        start = source.index('"Bulk track persist failed"')
        block = source[start:start + 1400]
        assert "raise" in block, (
            "a database outage while saving must not be swallowed per-album"
        )
        assert "recovering from a restart" in block, (
            "the string fallback covers errors wrapped by another layer"
        )
        assert "isinstance(exc, _DbUnavailable)" in block
