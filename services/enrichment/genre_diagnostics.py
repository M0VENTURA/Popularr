"""Shared genre diagnostic envelope for every generated-genre commit."""

from __future__ import annotations

import json
from typing import Any, Mapping

from services.popularity.rating_v2.identity import genre_input_hash

PIPELINE_VERSION = "3"


def diagnostic_values(row: Mapping[str, Any], genres: str) -> dict[str, Any]:
    tokens = [token.strip() for token in str(genres or "").replace(";", ",").split(",") if token.strip()]
    core = tokens[:3]
    markers = tokens[3:]
    diag = {
        "pipeline_version": PIPELINE_VERSION,
        "final_core_genres": core,
        "final_markers": markers,
    }
    try:
        digest = genre_input_hash(row, engine_version=3, config_fingerprint="")
    except Exception:
        digest = ""
    return {
        "genre_input_hash": digest,
        "genre_diagnostics": json.dumps(diag, sort_keys=True),
        "genre_pipeline_version": PIPELINE_VERSION,
    }


def diagnostic_params(row: Mapping[str, Any], genres: str) -> dict[str, Any]:
    values = diagnostic_values(row, genres)
    return {
        "g_hash": values["genre_input_hash"],
        "g_diag": values["genre_diagnostics"],
        "g_ver": values["genre_pipeline_version"],
    }


DIAGNOSTIC_SQL_SET = (
    "genre_input_hash = :g_hash, "
    "genre_diagnostics = :g_diag, "
    "genre_pipeline_version = :g_ver"
)
