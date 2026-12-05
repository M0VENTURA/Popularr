"""Phase 5 dry-run report downloads return real file bytes."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.popularity.rating_v2 import phase5_job


@pytest.mark.asyncio
async def test_report_downloads_return_files(client, tmp_path, monkeypatch):
    report = tmp_path / phase5_job.REPORT_FILE
    report.write_text('{"status":"done"}', encoding="utf-8")
    csv_file = tmp_path / phase5_job.CSV_FILE
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
    monkeypatch.setattr(phase5_job, "_path", lambda name: Path(tmp_path) / name)

    response = await client.get("/api/phase5/dry-run/report")
    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert await response.get_data() == b'{"status":"done"}'

    response = await client.get("/api/phase5/dry-run/report.csv")
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert (await response.get_data()).splitlines() == [b"a,b", b"1,2"]


@pytest.mark.asyncio
async def test_missing_report_is_a_clear_404(client, tmp_path, monkeypatch):
    monkeypatch.setattr(phase5_job, "_path", lambda name: Path(tmp_path) / name)
    response = await client.get("/api/phase5/dry-run/report.csv")
    assert response.status_code == 404
    assert (await response.get_json())["error"] == "no report yet"
