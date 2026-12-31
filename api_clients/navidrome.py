"""Navidrome API client.

This module is intentionally HTTP-focused.

Responsibilities kept here:
- Build Subsonic/Navidrome request parameters.
- Call Navidrome HTTP endpoints.
- Return raw/near-raw API data.
- Playlist/star/scan endpoint wrappers.
- Surface Subsonic-level errors (status="failed") that arrive as HTTP 200,
  per https://www.navidrome.org/docs/developers/subsonic-api/ and the
  underlying Subsonic/OpenSubsonic spec.

Responsibilities moved out:
- Artist-index orchestration -> services.scanning.navidrome_service
- Concurrent multi-page fetching -> services.scanning.navidrome_service
- Track metadata normalization -> services.scanning.metadata_extractor
- DB writes -> db.repositories.tracks / db.repositories.scan_repository

Non-JSON response handling:
    Navidrome falls back to XML when it cannot honour ``f=json`` — which
    happens on some error paths. An XML body therefore may carry
    ``status="failed"``. Treating any non-JSON 2xx body as success reported
    rejected mutations as successful writes, so the status attribute is now
    parsed out of non-JSON bodies before deciding.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

import structlog

from api_clients.http_utils import create_retry_client

#: A single Navidrome call slower than this is logged at DEBUG, so a slow
#: endpoint is visible in context without a full stats dump.
_SLOW_CALL_SECONDS = 5.0

logger = structlog.get_logger(__name__)

# Dedicated session for Navidrome with its OWN connection pool.
navidrome_session = create_retry_client(
    retries=1,
    backoff=0.5,
    status_forcelist=(429, 502, 503, 504),
    timeout=15.0,
)

_DEFAULT_RETRIES = 0
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_NON_RETRYABLE_STATUSES = frozenset({400, 401, 403, 404, 405, 409, 410})

_nav_error_log_ts: dict[str, float] = {}
_NAV_ERROR_LOG_COOLDOWN_SECONDS = 60.0

# Subsonic API error codes, per https://subsonic.org/pages/api.jsp and the
# OpenSubsonic clarifications (codes 42-44 are OpenSubsonic additions).
# Every response is wrapped in a `subsonic-response` envelope carrying a
# `status` field ("ok" or "failed") - a "failed" status still arrives over
# HTTP 200, so it must be checked explicitly rather than relying on
# raise_for_status().
_SUBSONIC_ERROR_MESSAGES = {
    0: "Generic error",
    10: "Required parameter is missing",
    20: "Incompatible Subsonic REST protocol version - client must upgrade",
    30: "Incompatible Subsonic REST protocol version - server must upgrade",
    40: "Wrong username or password",
    41: "Token authentication not supported for LDAP users",
    42: "Authentication mechanism not supported by server",
    43: "Conflicting authentication mechanisms provided",
    44: "Invalid API key",
    50: "User is not authorized for the given operation",
    60: "Trial period for the Subsonic server is over",
    70: "The requested data was not found",
}
# Code 70 ("not found") is routine - many callers legitimately probe for
# things that don't exist (e.g. getStarred2 falling back to getStarred).
# Everything else indicates a real problem worth a warning-level log.
_SUBSONIC_NON_ERROR_CODES = frozenset({70})
# Auth-related codes where retrying the exact same request is pointless.
_SUBSONIC_AUTH_ERROR_CODES = frozenset({40, 41, 42, 43, 44, 50})

#: Navidrome's SQLite backend answers a write with
#: ``Internal Server Error: database is locked`` (over HTTP 200) while its own
#: scanner — or another write — holds the database lock. The rejection is
#: TRANSIENT and the lock is released shortly after, so a playlist REPLACE
#: (idempotent) is retried with backoff instead of leaving the playlist stale.
_PLAYLIST_WRITE_ATTEMPTS = 4
_PLAYLIST_WRITE_RETRY_BASE_SECONDS = 0.5


def _is_database_locked(result: Any) -> bool:
    """True for Navidrome's transient SQLite "database is locked" rejection."""
    if not isinstance(result, dict) or result.get("status") != "failed":
        return False
    message = str((result.get("error") or {}).get("message") or "").casefold()
    return "database is locked" in message or "database table is locked" in message

# Navidrome answers with an XML envelope when it cannot serve JSON. The
# status/error attributes still need to be honoured.
_XML_STATUS_RE = re.compile(r'\bstatus\s*=\s*"([^"]+)"', re.IGNORECASE)
_XML_ERROR_CODE_RE = re.compile(r'\bcode\s*=\s*"(\d+)"', re.IGNORECASE)
_XML_ERROR_MESSAGE_RE = re.compile(r'\bmessage\s*=\s*"([^"]*)"', re.IGNORECASE)


def _playlist_denied_hint(
    playlist_name: str | None,
    owner: str | None,
    configured_user: str | None,
) -> str:
    """Explain a Subsonic code 50 from ``updatePlaylist`` in terms that fit.

    Navidrome answers 50 for TWO failures — see ``server/subsonic/api.go``::

        case errors.Is(err, model.ErrNotAuthorized),
             errors.Is(err, model.ErrPlaylistNotEditable):
            // Subsonic has no code for "read-only resource"
            err = newError(responses.ErrorAuthorizationFail)

    i.e. "not an admin AND not the owner" (``checkWritable``) **and** "the
    playlist's tracks are not editable" — a smart ``.nsp`` or synced playlist
    (``checkTracksEditable``, which our track replace reaches because it has
    track changes).

    Which one it is depends on facts the caller already has. If the playlist is
    owned by the configured user, ownership cannot be the problem — so a 50
    from an owner/admin means READ-ONLY, and "make yourself an admin" could
    never be the fix. That wrong advice is exactly what was reported.
    """
    name = str(playlist_name or "").strip()
    owner = str(owner or "").strip()
    me = str(configured_user or "").strip()

    if owner and me and owner.casefold() == me.casefold():
        where = f" ({name})" if name else ""
        return (
            "read-only playlist" + where + ": Navidrome will not let anyone "
            "edit its tracks (a smart/.nsp or synced playlist) and reports that "
            "as code 50 'not authorized' — PERMISSIONS ARE NOT THE PROBLEM, so "
            "making this user an admin will not help. Delete this playlist in "
            "Navidrome (or the .nsp that defines it) so Popularr recreates it "
            "as a regular playlist"
        )

    scope = f"playlist '{name}' " if name else "this playlist "
    fix = (
        "Navidrome reports BOTH as code 50. Make this user an admin in "
        "Navidrome, or delete the playlist there so it is recreated under "
        "this user"
    )
    if owner and me:
        # Don't ASSERT this user is not an admin — we don't know, and the
        # reported case was an admin. State the two possibilities instead.
        return (
            f"not authorized: {scope}is owned by '{owner}', not '{me}'. Either "
            "it is an ownership limit (only an admin may edit a playlist they "
            "do not own) or the playlist's tracks are not editable (a smart/"
            f".nsp or synced playlist). {fix}"
        )
    return (
        "not authorized: the configured Navidrome user does not own this "
        "playlist and is not an admin. Either it is an ownership limit or the "
        f"playlist's tracks are not editable (a smart/.nsp or synced "
        f"playlist). {fix}"
    )


def _md5_hex(value: str) -> str:
    """Return the hex MD5 digest of a string."""
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def _parse_non_json_envelope(body: str) -> dict[str, Any] | None:
    """Extract a Subsonic envelope from a non-JSON (XML) response body.

    Returns a dict shaped like the JSON envelope, or ``None`` when the body
    carries no recognisable ``subsonic-response``.

    This exists because Navidrome returns XML on some error paths even when
    ``f=json`` was requested. Assuming any non-JSON 2xx body meant success
    caused rejected ``updatePlaylist`` calls to be logged as successful
    in-place updates.
    """
    text = (body or "").strip()
    if not text or "subsonic-response" not in text:
        return None

    status_match = _XML_STATUS_RE.search(text)
    if not status_match:
        return None

    envelope: dict[str, Any] = {"status": status_match.group(1).strip().lower()}
    if envelope["status"] == "failed":
        error: dict[str, Any] = {}
        code_match = _XML_ERROR_CODE_RE.search(text)
        if code_match:
            try:
                error["code"] = int(code_match.group(1))
            except (TypeError, ValueError):
                pass
        message_match = _XML_ERROR_MESSAGE_RE.search(text)
        if message_match:
            error["message"] = message_match.group(1)
        envelope["error"] = error
    return envelope


def _scan_epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except (TypeError, ValueError):
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _recent_scan_covers_write(
    last_scan: Any,
    latest_write_epoch: float | None,
    grace_seconds: float,
    *,
    now: float | None = None,
) -> bool:
    if grace_seconds <= 0:
        return False
    last_epoch = _scan_epoch(last_scan)
    if last_epoch is None:
        return False
    current = time.time() if now is None else now
    age = current - last_epoch
    if age > grace_seconds or age < -300:
        return False
    if latest_write_epoch is None:
        return True
    try:
        return last_epoch >= float(latest_write_epoch)
    except (TypeError, ValueError):
        return False


def _coerce_modified_ts(value: Any) -> int | None:
    """Normalise a timestamp into epoch seconds for modified/ifModifiedSince."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return int(float(s))
        except (TypeError, ValueError):
            pass
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except (TypeError, ValueError):
            return None
    try:
        return int(value.timestamp())
    except (AttributeError, TypeError):
        return None


def _log_throttled_error(endpoint: str, exc: Exception, prefix: str = "Navidrome request failed") -> None:
    """Throttle repeated failures per endpoint to avoid log spam when offline."""
    # Transient timeouts (server busy mid-scan, connection stall) are expected
    # and non-fatal — log them at WARNING so error.log stays clean of the
    # repeated "timed out" noise (the reported getScanStatus / setRating
    # ReadTimeout spam during Navidrome scans).  Hard failures (auth, 4xx/5xx)
    # stay at ERROR.
    _transient = type(exc).__name__ in (
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "Timeout",
        "ConnectionError",
        "ConnectError",
        "RemoteProtocolError",
    )
    _level = "warning" if _transient else "error"

    _now = time.time()
    _last = _nav_error_log_ts.get(endpoint, 0.0)
    if _now - _last >= _NAV_ERROR_LOG_COOLDOWN_SECONDS:
        _nav_error_log_ts[endpoint] = _now
        getattr(logger, _level)(
            prefix,
            endpoint=endpoint,
            error=str(exc),
            error_type=type(exc).__name__,
        )
    else:
        logger.debug(
            f"{prefix} (suppressed)",
            endpoint=endpoint,
            error=str(exc),
            error_type=type(exc).__name__,
        )


def _log_subsonic_status(result: dict[str, Any], endpoint: str) -> None:
    """Log a Subsonic-level error carried in an HTTP-200 envelope.

    The Subsonic/OpenSubsonic response envelope always has a `status` field
    ("ok" or "failed"); on failure it also carries an `error: {code, message}`
    object. This never raises an HTTP error, so without this check, auth
    failures, authorization errors, and version mismatches look identical to
    "no data found" to every caller that just does `data.get(key, default)`.
    """
    if not isinstance(result, dict) or result.get("status") != "failed":
        return

    error = result.get("error") or {}
    code = error.get("code")
    message = error.get("message") or _SUBSONIC_ERROR_MESSAGES.get(code, "Unknown Subsonic error")

    if code in _SUBSONIC_NON_ERROR_CODES:
        logger.debug("Navidrome: requested data not found", endpoint=endpoint, code=code, message=message)
    else:
        logger.warning("Navidrome API returned a failed status", endpoint=endpoint, code=code, message=message)


# ---------------------------------------------------------------------------
# Process-wide call statistics
# ---------------------------------------------------------------------------
#
# The per-instance stats below answer "what did THIS client do". A scan builds
# several clients (art, ratings, playlists), and a shared accessor is not always
# reachable from where the summary belongs, so the same accumulation is mirrored
# into a module-level registry. It is read-only instrumentation: nothing here
# changes a request.
_GLOBAL_STATS: dict[str, dict[str, float]] = {}
_GLOBAL_STATS_LOCK = threading.Lock()


def _accumulate(stats: dict[str, dict[str, float]], key: str, elapsed_s: float, ok: bool) -> None:
    row = stats.get(key)
    if row is None:
        row = {"calls": 0.0, "ok": 0.0, "failed": 0.0, "total_s": 0.0, "max_s": 0.0}
        stats[key] = row
    row["calls"] += 1.0
    row["total_s"] += elapsed_s
    if elapsed_s > row["max_s"]:
        row["max_s"] = elapsed_s
    if ok:
        row["ok"] += 1.0
    else:
        row["failed"] += 1.0


def _format_stats_snapshot(stats: dict[str, dict[str, float]], top: int) -> str:
    if not stats:
        return ""
    total_calls = sum(row.get("calls", 0.0) for row in stats.values())
    total_s = sum(row.get("total_s", 0.0) for row in stats.values())
    failed = sum(row.get("failed", 0.0) for row in stats.values())
    ordered = sorted(stats.items(), key=lambda item: item[1].get("total_s", 0.0), reverse=True)
    parts: list[str] = []
    for key, row in ordered[: max(1, top)]:
        calls = int(row.get("calls", 0) or 0)
        spent = float(row.get("total_s", 0.0) or 0.0)
        avg = spent / calls if calls else 0.0
        parts.append(
            f"{key} {calls}x {spent:.1f}s "
            f"(avg {avg:.3f}s, max {row.get('max_s', 0.0):.1f}s, "
            f"{int(row.get('failed', 0) or 0)} failed)"
        )
    return (
        f"{int(total_calls)} call(s), {total_s:.1f}s total, "
        f"{int(failed)} failed — " + "; ".join(parts)
    )


def get_global_api_call_stats() -> dict[str, dict[str, float]]:
    with _GLOBAL_STATS_LOCK:
        return {key: dict(row) for key, row in _GLOBAL_STATS.items()}


def reset_global_api_call_stats() -> None:
    with _GLOBAL_STATS_LOCK:
        _GLOBAL_STATS.clear()


def format_global_api_call_stats(*, top: int = 6) -> str:
    """Busiest Navidrome endpoints since the last reset, for the scan log."""
    return _format_stats_snapshot(get_global_api_call_stats(), top)


class NavidromeClient:
    """HTTP client for Navidrome's Subsonic/OpenSubsonic API."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        http_session: Any = None,
        use_token_auth: bool = True,
        is_import: bool = False,
        music_folder_id: str | None = None,
        bypass_import_gate: bool = False,
    ):
        self.base_url = str(base_url or "").rstrip("/")
        if self.base_url and not re.match(r"^https?://", self.base_url, re.IGNORECASE):
            self.base_url = "http://" + self.base_url

        self.username = username or ""
        self.password = password or ""
        self.session = http_session or navidrome_session
        self.use_token_auth = use_token_auth
        #: True only for the client the Navidrome IMPORT builds for itself.
        #:
        #: The import defers OTHER work's incidental Subsonic traffic while it
        #: runs (see ``services/navidrome/import_gate``), and it must not defer
        #: its OWN — that would deadlock it against itself. Claiming the flag at
        #: construction is what separates the two, rather than trying to infer
        #: intent from the endpoint name alone.
        self.is_import = bool(is_import)
        #: Explicit user-facing reads (e.g. opening the Playlists page) should
        #: not silently come back empty just because a scheduled import is
        #: running; those callers set this to skip the deferral.
        self.bypass_import_gate = bool(bypass_import_gate)
        #: Restrict enumeration/search to ONE Navidrome library. Empty means
        #: "whatever the account can see", which is right for single-library
        #: servers. Multi-library installations need the id from getMusicFolders,
        #: otherwise an import only ever sees the default library.
        if music_folder_id is None:
            # Default to the primary account's configured library, so every
            # existing construction site picks it up without being touched.
            try:
                from helpers.config_helpers import get_navidrome_first_user

                music_folder_id = (
                    get_navidrome_first_user() or {}
                ).get("music_folder_id", "")
            except Exception:
                music_folder_id = ""
        self.music_folder_id = str(music_folder_id or "").strip()
        self._stats_cache: dict[str, Any] | None = None
        self._last_stats_time = 0.0
        # Session token for Navidrome's NATIVE API (playlist artwork upload,
        # ``/auth/login``).  Cached per client and dropped on a 401.
        self._native_token: str = ""
        #: Per-endpoint call count + timing. Read-only instrumentation used to
        #: decide whether the DELTA source / native API is worth changing; it
        #: never alters a request. Guarded because album-prefetch threads share
        #: one client.
        self._api_stats: dict[str, dict[str, float]] = {}
        self._api_stats_lock = threading.Lock()

    def _music_folder_params(self) -> dict[str, Any]:
        return {"musicFolderId": self.music_folder_id} if self.music_folder_id else {}

    # ------------------------------------------------------------------
    # Read-only call instrumentation
    # ------------------------------------------------------------------
    def _record_api_call(
        self, method: str, endpoint: str, elapsed_s: float, ok: bool
    ) -> None:
        """Accumulate one call's count/timing. Never changes behaviour."""
        key = f"{method} {endpoint}"
        with self._api_stats_lock:
            _accumulate(self._api_stats, key, elapsed_s, ok)
        with _GLOBAL_STATS_LOCK:
            _accumulate(_GLOBAL_STATS, key, elapsed_s, ok)
        if elapsed_s >= _SLOW_CALL_SECONDS:
            logger.debug(
                "Slow Navidrome call",
                method=method,
                endpoint=endpoint,
                elapsed_s=round(elapsed_s, 2),
            )

    def get_api_call_stats(self) -> dict[str, dict[str, float]]:
        """A snapshot of per-endpoint ``{calls, ok, failed, total_s, max_s}``."""
        with self._api_stats_lock:
            return {key: dict(row) for key, row in self._api_stats.items()}

    def reset_api_call_stats(self) -> None:
        with self._api_stats_lock:
            self._api_stats.clear()

    def format_api_call_stats(self, *, top: int = 6) -> str:
        """One-line summary, busiest endpoints first. Empty when no calls."""
        return _format_stats_snapshot(self.get_api_call_stats(), top)

    def _defer_for_import(self, endpoint: str) -> bool:
        """True when this request should be skipped because an import is running.

        Only the IMPORT sets the gate, and only incidental endpoints are
        deferred — the import's own client is exempt (``self.is_import``) so it
        can never wait on itself.
        """
        if self.is_import or self.bypass_import_gate:
            return False
        try:
            from services.navidrome.import_gate import defer_reason, should_defer

            if should_defer(endpoint):
                logger.debug(
                    "Navidrome request deferred",
                    endpoint=endpoint,
                    reason=defer_reason(),
                )
                return True
        except Exception:
            # Fail OPEN: a broken gate must not disable rating sync, playlist
            # sync or cover art. See the gate module's docstring.
            return False
        return False

    # ------------------------------------------------------------------
    # Core request helpers
    # ------------------------------------------------------------------
    def _build_params(self, **kwargs: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "u": self.username,
            "v": "1.16.1",
            "c": "popularr",
            "f": "json",
        }
        if self.use_token_auth and self.password:
            # A fresh salt (>= 6 chars, per spec) is generated for every
            # call - salts must never be reused across requests.
            salt = f"{random.getrandbits(64):016x}"
            params["t"] = _md5_hex(self.password + salt)
            params["s"] = salt
        else:
            params["p"] = self.password
        params.update(kwargs)
        return params

    def _maybe_fallback_to_password_auth(self, result: dict[str, Any], endpoint: str) -> bool:
        """Handle Subsonic error 41 (LDAP-backed servers reject token auth).

        Per Navidrome/Subsonic behaviour, LDAP-backed servers cannot validate
        the salted token scheme and return error 41. The documented recovery
        is to fall back to cleartext/`p=` auth. Returns True if a fallback
        was just applied (caller should retry the request once).
        """
        if not isinstance(result, dict) or result.get("status") != "failed":
            return False
        if not self.use_token_auth or not self.password:
            return False
        error_code = (result.get("error") or {}).get("code")
        if error_code != 41:
            return False

        logger.warning(
            "Navidrome rejected token auth (LDAP-backed server); falling back to password auth",
            endpoint=endpoint,
        )
        self.use_token_auth = False
        return True

    def _get_subsonic_response(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """Timed wrapper: counts and times the call, behaviour unchanged."""
        if self._defer_for_import(endpoint):
            return {}
        started = time.monotonic()
        ok = False
        try:
            result = self._get_subsonic_response_raw(endpoint, **kwargs)
            ok = not (isinstance(result, dict) and result.get("status") == "failed")
            return result
        finally:
            self._record_api_call("GET", endpoint, time.monotonic() - started, ok)

    def _get_subsonic_response_raw(self, endpoint: str, *, timeout: int = 30, retries: int = _DEFAULT_RETRIES, **params: Any) -> dict[str, Any]:
        if self._defer_for_import(endpoint):
            return {}
        if not self.base_url:
            raise ValueError(
                "Navidrome base_url is empty — Navidrome is not configured. "
                "Complete the setup wizard or check config.yaml navidrome_users."
            )
        url = f"{self.base_url}/rest/{endpoint}"
        last_error: Exception | None = None
        retry_flag = True
        auth_fallback_attempted = False

        for attempt in range(1 + max(0, retries)):
            try:
                response = self.session.get(url, params=self._build_params(**params), timeout=timeout)

                if response.status_code in _RETRYABLE_STATUSES and attempt < retries:
                    wait = 0.5 * (attempt + 1)
                    logger.debug("Navidrome returned retryable HTTP status", endpoint=endpoint, status=response.status_code, retry_in=wait)
                    time.sleep(wait)
                    continue

                if response.status_code in _NON_RETRYABLE_STATUSES:
                    retry_flag = False
                    response.raise_for_status()

                response.raise_for_status()

                # Some Subsonic servers (Navidrome included) return HTTP 200 with
                # an EMPTY body for some endpoints (e.g. updatePlaylist). Treat
                # an empty body as a successful empty response, not an error.
                if not response.content or not response.text.strip():
                    return {}

                try:
                    result = response.json().get("subsonic-response", {}) or {}
                except (json.JSONDecodeError, ValueError):
                    # A 2xx with a non-JSON body is usually an XML envelope.
                    # It can still carry status="failed", so parse it rather
                    # than assuming the call succeeded.
                    parsed = _parse_non_json_envelope(response.text or "")
                    if parsed is None:
                        logger.debug(
                            "Navidrome endpoint returned unrecognised non-JSON 2xx body — treating as empty",
                            endpoint=endpoint,
                            body=(response.text or "")[:120],
                        )
                        return {}
                    logger.debug(
                        "Navidrome endpoint returned an XML envelope",
                        endpoint=endpoint,
                        status=parsed.get("status"),
                    )
                    result = parsed

                if not result:
                    logger.warning("Navidrome returned empty subsonic-response", endpoint=endpoint)
                    return result

                # A "failed" status arrives over HTTP 200, so it must be
                # checked explicitly - raise_for_status() above never catches it.
                if result.get("status") == "failed":
                    if not auth_fallback_attempted and self._maybe_fallback_to_password_auth(result, endpoint):
                        auth_fallback_attempted = True
                        continue  # retry immediately with password auth
                    _log_subsonic_status(result, endpoint)

                return result

            except Exception as exc:
                last_error = exc
                if retry_flag and attempt < retries:
                    wait = 0.5 * (attempt + 1)
                    logger.debug("Navidrome request failed, retrying", endpoint=endpoint, retry_in=wait, error=str(exc))
                    time.sleep(wait)
                    continue

        if last_error:
            # getSongs is known to 404 on newer Navidrome versions. Since the orchestrator
            # safely falls back to get_indexes/get_albums, we demote this to a debug log to
            # stop it from throwing massive ERROR tracebacks into the logs.
            is_404 = getattr(last_error, "response", None) is not None and getattr(last_error.response, "status_code", None) == 404
            if endpoint == "getSongs" and is_404:
                logger.debug(f"Navidrome {endpoint} endpoint returned 404 (expected on newer versions) — returning empty")
            else:
                _log_throttled_error(endpoint, last_error, prefix=f"Navidrome {endpoint} failed after {retries + 1} attempts")
        return {}

    def _post_subsonic_response(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """Timed wrapper: counts and times the call, behaviour unchanged."""
        if self._defer_for_import(endpoint):
            # An empty success body, which is exactly what an update returns on
            # success — so a deferred write is indistinguishable from a no-op
            # and callers need no special case.
            return {"status": "ok"}
        started = time.monotonic()
        ok = False
        try:
            result = self._post_subsonic_response_raw(endpoint, **kwargs)
            ok = not (isinstance(result, dict) and result.get("status") == "failed")
            return result
        finally:
            self._record_api_call("POST", endpoint, time.monotonic() - started, ok)

    def _post_subsonic_response_raw(self, endpoint: str, *, timeout: int = 60, **params: Any) -> dict[str, Any]:
        if self._defer_for_import(endpoint):
            # An empty success body, which is exactly what an update returns on
            # success — so a deferred write is indistinguishable from a no-op
            # and callers need no special case.
            return {"status": "ok"}
        _body = self._build_params(**params) or {}
        url = f"{self.base_url}/rest/{endpoint}"
        try:
            response = self.session.post(url, data=_body, timeout=timeout)
            response.raise_for_status()
            # Some Subsonic servers (Navidrome included) return HTTP 200 with an
            # EMPTY body for mutation endpoints like updatePlaylist — an empty
            # body is the success response, not an error. Treat it as ok.
            if not response.content or not response.text.strip():
                return {"status": "ok"}

            try:
                result = response.json().get("subsonic-response", {}) or {}
            except (json.JSONDecodeError, ValueError):
                # Navidrome returns an XML envelope on some error paths even
                # when f=json was requested, and that envelope can say
                # status="failed". Blanket-treating a non-JSON 2xx body as
                # success reported rejected mutations as successful writes,
                # so the status is parsed out before deciding.
                parsed = _parse_non_json_envelope(response.text or "")
                if parsed is None:
                    logger.debug(
                        "Navidrome mutation endpoint returned unrecognised non-JSON 2xx body — treating as success",
                        endpoint=endpoint,
                        body=(response.text or "")[:120],
                    )
                    return {"status": "ok"}
                if parsed.get("status") == "failed":
                    logger.warning(
                        "Navidrome mutation rejected in a non-JSON envelope",
                        endpoint=endpoint,
                        code=(parsed.get("error") or {}).get("code"),
                        message=(parsed.get("error") or {}).get("message"),
                        body=(response.text or "")[:200],
                    )
                result = parsed

            if result.get("status") == "failed":
                if self._maybe_fallback_to_password_auth(result, endpoint):
                    _body = self._build_params(**params)
                    response = self.session.post(url, data=_body, timeout=timeout)
                    response.raise_for_status()
                    try:
                        result = response.json().get("subsonic-response", {}) or {}
                    except (json.JSONDecodeError, ValueError):
                        result = _parse_non_json_envelope(response.text or "") or {"status": "ok"}
                    if result.get("status") == "failed":
                        _log_subsonic_status(result, endpoint)
            else:
                _log_subsonic_status(result, endpoint)
            return result
        except Exception as exc:
            _log_throttled_error(endpoint, exc, prefix=f"Navidrome {endpoint} POST failed")
            return {}

    # ------------------------------------------------------------------
    # Library read endpoints
    # ------------------------------------------------------------------
    def get_artists(self, artist_ids: list[str] | None = None) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response(
                "getArtists", timeout=60, **self._music_folder_params()
            )
            index_groups = data.get("artists", {}).get("index", []) or []
            filter_ids = set(artist_ids or [])
            artists: list[dict[str, Any]] = []

            for group in index_groups:
                for artist in group.get("artist", []) or []:
                    if filter_ids and artist.get("id") not in filter_ids:
                        continue
                    artists.append(artist)
            return artists
        except Exception as exc:
            logger.error("Failed to fetch artists", error=str(exc))
            return []

    def get_albums(self, artist_id: str | None = None, page_size: int = 200) -> list[dict[str, Any]]:
        if artist_id:
            return self.fetch_artist_albums(artist_id)

        albums: list[dict[str, Any]] = []
        offset = 0
        size = min(int(page_size or 200), 500)
        while True:
            try:
                data = self._get_subsonic_response(
                    "getAlbumList2",
                    timeout=90,
                    type="alphabeticalByName",
                    size=size,
                    offset=offset,
                    **self._music_folder_params(),
                )
                page = data.get("albumList2", {}).get("album", []) or []
                if not page:
                    break
                albums.extend(page)
                if len(page) < size:
                    break
                offset += size
            except Exception as exc:
                logger.error("Failed to fetch album list", offset=offset, error=str(exc))
                break
        return albums

    def get_album_list2_page(self, list_type: str = "newest", size: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response(
                "getAlbumList2",
                timeout=90,
                type=list_type,
                size=min(int(size or 200), 500),
                offset=offset,
                **self._music_folder_params(),
            )
            return data.get("albumList2", {}).get("album", []) or []
        except Exception as exc:
            logger.error("Failed to fetch album list page", list_type=list_type, offset=offset, error=str(exc))
            return []

    def fetch_artist_albums(self, artist_id: str) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getArtist", timeout=60, id=artist_id)
            return data.get("artist", {}).get("album", []) or []
        except Exception as exc:
            logger.error("Failed to fetch albums for artist", artist_id=artist_id, error=str(exc))
            return []

    def fetch_album_tracks(self, album_id: str) -> dict[str, Any]:
        empty = {"tracks": [], "artist": "", "artistId": "", "name": "", "id": ""}
        try:
            data = self._get_subsonic_response("getAlbum", timeout=60, id=album_id)
            album = data.get("album", {}) or {}
            return {
                "tracks": album.get("song", []) or [],
                "artist": album.get("artist", "") or "",
                "artistId": album.get("artistId", "") or "",
                "name": album.get("name", "") or "",
                "id": album.get("id", "") or "",
            }
        except Exception as exc:
            logger.error("Failed to fetch tracks for album", album_id=album_id, error=str(exc))
            return empty

    def get_song(self, song_id: str) -> dict[str, Any]:
        try:
            data = self._get_subsonic_response("getSong", timeout=10, id=song_id)
            return data.get("song", {}) or {}
        except Exception as exc:
            logger.debug("Failed to fetch extended song metadata", song_id=song_id, error=str(exc))
            return {}

    def get_songs(self, offset: int = 0, size: int = 500, modified: Any = None) -> list[dict[str, Any]]:
        # NOTE: `getSongs` is not part of the official Subsonic/OpenSubsonic
        # endpoint list (see navidrome.org/docs/developers/subsonic-api) - it
        # appears to be a Navidrome-internal/undocumented endpoint. It works
        # today, but since it isn't part of the published compatibility
        # contract, it could change or disappear in a future Navidrome
        # release without notice. Keep get_indexes()/get_albums() as the
        # documented fallback paths for full-library enumeration.
        try:
            params: dict[str, Any] = {
                "offset": offset, "size": size, **self._music_folder_params()
            }
            ts = _coerce_modified_ts(modified)
            if ts is not None:
                params["modified"] = ts
            data = self._get_subsonic_response("getSongs", timeout=60, **params)
            return data.get("songs", {}).get("song", []) or []
        except Exception as exc:
            logger.debug("Failed to fetch songs", offset=offset, error=str(exc))
            return []

    def get_indexes(self, if_modified_since: Any = None) -> dict[str, Any]:
        try:
            params: dict[str, Any] = {**self._music_folder_params()}
            ts = _coerce_modified_ts(if_modified_since)
            if ts is not None:
                # ifModifiedSince is documented as milliseconds since epoch.
                params["ifModifiedSince"] = ts * 1000
            data = self._get_subsonic_response("getIndexes", timeout=60, **params)
            return data.get("indexes", {}) or {}
        except Exception as exc:
            logger.debug("Failed to fetch indexes", if_modified_since=if_modified_since, error=str(exc))
            return {}

    # ------------------------------------------------------------------
    # Playlist endpoints
    # ------------------------------------------------------------------
    @staticmethod
    def _is_smart_playlist(
        playlist: dict[str, Any], *, current_username: str = ""
    ) -> bool:
        if not isinstance(playlist, dict):
            return False
        if playlist.get("smart") in (True, "true", "True", 1, "1"):
            return True
        if playlist.get("isSmart") in (True, "true", "True", 1, "1"):
            return True
        if playlist.get("criteria"):
            return True
        if str(playlist.get("type") or "").strip().lower() == "smart":
            return True
        # Navidrome's Subsonic ``getPlaylists`` does NOT send smart/isSmart/
        # criteria. OpenSubsonic's ``readonly`` is the available signal: a smart
        # playlist is always read-only, and once evaluated carries
        # ``validUntil``. (``readonly`` is also true for another user's
        # non-editable playlist, so only treat that as smart when owner matches
        # or no username is known.)
        if playlist.get("validUntil") or playlist.get("valid_until"):
            return True
        readonly = (
            playlist.get("readonly")
            if playlist.get("readonly") is not None
            else playlist.get("readOnly")
        )
        if readonly in (True, "true", "True", 1, "1"):
            owner = str(playlist.get("owner") or "").strip().casefold()
            current = str(current_username or "").strip().casefold()
            if not current or not owner or owner == current:
                return True
        return False

    def fetch_all_playlists(self) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getPlaylists", timeout=30)
            container = data.get("playlists")
            if isinstance(container, dict):
                playlists = container.get("playlist", []) or []
            elif isinstance(container, list):
                playlists = container
            else:
                playlists = []
            if isinstance(playlists, dict):
                playlists = [playlists]
            for playlist in playlists:
                if not isinstance(playlist, dict):
                    continue
                playlist["type"] = (
                    "smart"
                    if self._is_smart_playlist(
                        playlist, current_username=self.username
                    )
                    else "regular"
                )
            return [p for p in playlists if isinstance(p, dict)]
        except Exception as exc:
            logger.error("Failed to fetch playlists", error=str(exc))
            return []

    def fetch_playlist(self, playlist_id: str, timeout: int = 60) -> dict[str, Any]:
        """Fetch one playlist.

        NOTE FOR CALLERS: the Subsonic ``entry`` list is re-exposed as
        ``tracks``. Reading ``entry`` from this return value always misses.

        The default timeout is 60s rather than 30s: fetching a 100-track
        playlist was timing out during change detection, and a timeout here
        is indistinguishable from an empty playlist to naive callers.
        """
        try:
            data = self._get_subsonic_response("getPlaylist", timeout=timeout, id=playlist_id)
            if not data or data.get("status") == "failed":
                return {}
            playlist = data.get("playlist", {}) or {}
            if not playlist:
                return {}
            playlist["type"] = (
                "smart"
                if self._is_smart_playlist(
                    playlist, current_username=self.username
                )
                else "regular"
            )
            playlist["tracks"] = playlist.pop("entry", []) or []
            return playlist
        except Exception as exc:
            logger.error("Failed to fetch playlist", playlist_id=playlist_id, error=str(exc))
            return {}

    def get_playlist_song_ids(self, playlist_id: str) -> list[str] | None:
        """Return a playlist's current ordered song IDs, or None if unknown.

        ``None`` means the contents could not be read (timeout, error, or an
        unexpected payload) and must NOT be confused with an empty playlist.
        """
        playlist = self.fetch_playlist(playlist_id)
        if not playlist:
            return None
        entries = playlist.get("tracks")
        if entries is None:
            song_count = playlist.get("songCount")
            try:
                if song_count is not None and int(song_count) == 0:
                    return []
            except (TypeError, ValueError):
                pass
            return None
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, (list, tuple)):
            return None
        ids = [str((e or {}).get("id") or "").strip() if isinstance(e, dict) else str(e or "").strip() for e in entries]
        return [value for value in ids if value]

    def find_playlist_by_name(self, name: str) -> dict[str, Any] | None:
        wanted = str(name or "").strip().lower()
        for playlist in self.fetch_all_playlists():
            if str(playlist.get("name") or "").strip().lower() == wanted:
                return playlist
        return None

    def delete_playlist(self, playlist_id: str) -> bool:
        try:
            data = self._get_subsonic_response("deletePlaylist", timeout=30, id=playlist_id)
            # Navidrome returns a 2xx with an EMPTY body for deletePlaylist
            # (like other mutation endpoints).  ``_get_subsonic_response``
            # returns {} for that — which is SUCCESS, not failure.  The old
            # ``data.get("status") == "ok"`` check made the dedupe/sweep
            # think every delete failed (so it logged "Could not delete
            # orphaned playlist" and the duplicate stayed in the UI on the
            # next fetch, even though the HTTP delete was accepted).
            if data.get("status") == "failed":
                # Was SILENT: the genre-playlist sweep treats False as "keep",
                # so an auth-rejected delete (code 50 — playlist not owned by
                # the configured non-admin user) left stale playlists behind
                # with no trace in the logs.
                _err = data.get("error") or {}
                _hint = None
                if int(_err.get("code") or 0) == 50:
                    _hint = (
                        "not authorized: the configured Navidrome user is not an "
                        "admin and does not own this playlist"
                    )
                logger.warning(
                    "Navidrome rejected playlist deletion",
                    playlist_id=playlist_id,
                    hint=_hint,
                    response=data,
                )
                return False
            return not data or data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to delete playlist", playlist_id=playlist_id, error=str(exc))
            return False

    def update_playlist_public(self, playlist_id: str, public: bool = True) -> bool:
        try:
            # ⚠️ A DEFERRED CALL MUST NOT REPORT SUCCESS.
            #
            # ``_get_subsonic_response`` answers a request it skipped with ``{}``
            # (see ``_defer_for_import``), and the empty-body-success rule below
            # turns that into ``True``. Callers then believe a playlist was made
            # public when nothing was ever sent — a silent lie, and worse than a
            # failure because nothing retries it.
            if self._defer_for_import("updatePlaylist"):
                logger.debug(
                    "Playlist visibility update deferred — Navidrome import running",
                    playlist_id=playlist_id,
                )
                return False
            data = self._get_subsonic_response(
                "updatePlaylist",
                timeout=30,
                playlistId=playlist_id,
                public="true" if public else "false",
            )
            # Empty-body-success contract (mutation endpoints).
            if data.get("status") == "failed":
                return False
            return not data or data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to update playlist public status", playlist_id=playlist_id, public=public, error=str(exc))
            return False

    # ------------------------------------------------------------------
    # Playlist cover art — Navidrome NATIVE API (not Subsonic).
    #
    # ``updatePlaylist`` in the Subsonic/OpenSubsonic spec has NO cover
    # parameter — its parameters are exactly
    # ``playlistId, name, comment, public, songIdToAdd, songIndexToRemove``
    # (https://opensubsonic.netlify.app/docs/endpoints/updateplaylist/).
    # This method used to POST the image there as a ``coverArt`` file:
    # Navidrome ignored the unknown parameter, answered ``status: ok``, and the
    # caller reported success — so playlist artwork silently never appeared.
    #
    # Navidrome's own web UI uploads through its NATIVE API, which the docs list
    # as the FIRST source in playlist artwork resolution ("Uploaded image"):
    #
    #     POST {base}/api/playlist/{id}/image     multipart, field "image"
    #
    # It needs a session token (``POST /auth/login``) and, for non-admin users,
    # ``EnableArtworkUpload`` (enabled by default). Upstream implementation:
    # ``server/nativeapi/playlists.go`` + ``server/nativeapi/image_upload.go``.
    # ------------------------------------------------------------------
    def native_login(self) -> str:
        """A Navidrome **legacy Web-UI API** session token, cached per client.

        ⚠️ NOT API v1. This posts to ``/auth/login`` and reads a ``token`` used
        with ``X-ND-Authorization`` — the surface Navidrome's own web UI uses.
        The documented API v1 lives under ``/api/v1`` with a Bearer grant
        ``secret`` (see ``api_clients/navidrome_v1.py``) and is the surface to
        build new integrations on. This legacy path is kept only for the
        playlist-artwork upload below, which v1 does not expose.

        Returns "" when the login fails, so callers can report a real reason
        instead of assuming the upload worked.
        """
        if self._native_token:
            return self._native_token
        if not self.base_url:
            return ""
        try:
            response = self.session.post(
                f"{self.base_url}/auth/login",
                json={"username": self.username, "password": self.password},
                timeout=15,
            )
            if response.status_code != 200:
                logger.debug(
                    "Navidrome native login rejected",
                    status=response.status_code,
                )
                return ""
            data = response.json() or {}
            token = str(data.get("token") or "").strip()
            self._native_token = token
            return token
        except Exception as exc:
            logger.debug("Navidrome native login failed", error=str(exc))
            return ""

    def upload_playlist_cover(
        self,
        playlist_id: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        *,
        timeout: float = 30.0,
    ) -> tuple[bool, str]:
        """Set a playlist's cover through Navidrome's native artwork upload.

        Returns ``(ok, reason)``. ``reason`` is always meaningful, so a caller
        can log WHY it failed — the previous implementation could only report
        success, which is how a permanent failure went unnoticed.

        Known reasons: ``""`` (ok), ``no_login``, ``disabled`` (the server
        requires ``EnableArtworkUpload`` for non-admin users),
        ``not_found`` (no such playlist), ``http_<code>``, and
        ``exception``.

        ⭐ THE TOKEN GOES IN ``X-ND-Authorization``, NOT ``Authorization``.
        Navidrome's own constant names it (``consts.UIAuthorizationHeader =
        "X-ND-Authorization"``) and its verifier reads exactly that header:

            jwtauth.Verify(auth.TokenAuth, tokenFromHeader,
                           jwtauth.TokenFromCookie, jwtauth.TokenFromQuery)
            // tokenFromHeader: r.Header.Get(consts.UIAuthorizationHeader)

        A standard ``Authorization: Bearer`` header is therefore NEVER seen —
        no token reaches the context, ``Authenticator`` answers 401 "Not
        authenticated" and the upload fails however many times it re-logs in.
        That was the reported permanent 401: the login SUCCEEDED (so the
        reason was never ``no_login``), yet every attempt was rejected.
        """
        if not playlist_id or not image_bytes:
            return False, "no_image"

        token = self.native_login()
        if not token:
            return False, "no_login"

        url = f"{self.base_url}/api/playlist/{playlist_id}/image"
        # The file field MUST be named "image": the handler reads it with
        # ``r.FormFile("image")`` and 400s with "missing image file" otherwise.
        filename = "cover.png" if "png" in str(mime_type).lower() else "cover.jpg"
        headers = {"X-ND-Authorization": f"Bearer {token}"}
        try:
            response = self.session.post(
                url,
                headers=headers,
                files={"image": (filename, image_bytes, mime_type)},
                timeout=timeout,
            )
            if response.status_code == 401:
                # The token expired between calls — re-login once and retry.
                self._native_token = ""
                token = self.native_login()
                if not token:
                    return False, "no_login"
                response = self.session.post(
                    url,
                    headers={"X-ND-Authorization": f"Bearer {token}"},
                    files={"image": (filename, image_bytes, mime_type)},
                    timeout=timeout,
                )
            if response.status_code == 403:
                return False, "disabled"
            if response.status_code == 404:
                return False, "not_found"
            if response.status_code >= 400:
                return False, f"http_{response.status_code}"
            return True, ""
        except Exception as exc:
            logger.debug("Playlist cover upload failed", playlist_id=playlist_id, error=str(exc))
            return False, "exception"

    def rename_playlist(self, playlist_id: str, name: str) -> bool:
        try:
            data = self._get_subsonic_response(
                "updatePlaylist",
                timeout=30,
                playlistId=playlist_id,
                name=name,
            )
            # Same empty-body-success contract as delete_playlist.
            if data.get("status") == "failed":
                return False
            return not data or data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to rename playlist", playlist_id=playlist_id, error=str(exc))
            return False

    def update_playlist_songs(
        self,
        playlist_id: str,
        song_ids: list[str],
        current_count: int | None = None,
        owner: str | None = None,
        playlist_name: str | None = None,
    ) -> bool:
        """Replace a playlist's songs in place.

        The replace is expressed as "remove every current index, then add the
        new IDs". Knowing the CURRENT track count is therefore mandatory: if
        the count is wrong or unknown, the removal is skipped and the new IDs
        are APPENDED, silently doubling the playlist.

        ``current_count`` lets a caller that already fetched the playlist pass
        the count in, avoiding a second ``getPlaylist`` round trip. When it is
        not supplied the count is fetched here, and the write is ABORTED if it
        cannot be determined.
        """
        try:
            if current_count is None:
                existing = self.get_playlist_song_ids(playlist_id)
                if existing is None:
                    logger.warning(
                        "Refusing to update playlist songs",
                        playlist_id=playlist_id,
                        reason=(
                            "current track count is unknown; the update would "
                            "append instead of replace and duplicate the playlist"
                        ),
                    )
                    return False
                current_count = len(existing)

            current_count = max(0, int(current_count))
            params: dict[str, Any] = {"playlistId": playlist_id}

            if current_count > 0:
                params["songIndexToRemove"] = list(range(0, current_count))
            if song_ids:
                params["songIdToAdd"] = [str(s) for s in song_ids if str(s or "").strip()]

            data: dict[str, Any] = {}
            for _attempt in range(1, _PLAYLIST_WRITE_ATTEMPTS + 1):
                data = self._post_subsonic_response("updatePlaylist", timeout=120, **params)
                if (
                    not _is_database_locked(data)
                    or _attempt >= _PLAYLIST_WRITE_ATTEMPTS
                ):
                    break
                _wait = _PLAYLIST_WRITE_RETRY_BASE_SECONDS * (2 ** (_attempt - 1))
                logger.warning(
                    "Navidrome database locked during playlist update — retrying",
                    playlist_id=playlist_id,
                    playlist=playlist_name,
                    attempt=_attempt,
                    attempts=_PLAYLIST_WRITE_ATTEMPTS,
                    retry_in_seconds=_wait,
                )
                time.sleep(_wait)
            ok = data.get("status") == "ok"
            if not ok:
                # Code 50 covers TWO failures — see ``_playlist_denied_hint``.
                # The playlist then keeps its old tracks forever, so spell out
                # WHICH one instead of only dumping the raw response.
                _err = data.get("error") or {}
                _hint = None
                if int(_err.get("code") or 0) == 50:
                    _hint = _playlist_denied_hint(
                        playlist_name, owner, self.username
                    )
                logger.warning(
                    "updatePlaylist songs rejected",
                    playlist_id=playlist_id,
                    playlist=playlist_name,
                    owner=owner,
                    removed=current_count,
                    added=len(song_ids or []),
                    hint=_hint,
                    response=data,
                )
            return ok
        except Exception as exc:
            logger.error("Failed to update playlist songs", playlist_id=playlist_id, error=str(exc))
            return False

    def create_playlist(self, name: str, song_ids: list[str], public: bool = True) -> dict[str, Any]:
        """Create a playlist, then apply visibility as a SECOND write.

        ⚠️ ``public`` CANNOT BE ESTABLISHED BY ``createPlaylist`` ITSELF.

        Navidrome's Subsonic handler reads only ``songId``, ``playlistId`` and
        ``name``, then calls ``playlists.Create(ctx, playlistId, name, songIds)``
        — and that Create signature has **no visibility parameter**
        (``core/playlists/playlists.go``; see also ``server/subsonic/playlists.go``):

            id, err := api.playlists.Create(ctx, playlistId, name, songIds)

        So a ``public=true`` sent with the create is **silently discarded** and
        the playlist is born PRIVATE. That is why an Essential Collection came
        out private even though the caller asked for public, and why it only
        ever became public when the separate ``sync_playlists_public`` pass
        happened to flip it afterwards — so the moment that pass was skipped or
        deferred, the playlists stopped being public.

        Visibility is settable only through ``updatePlaylist``, where Navidrome
        reads ``public`` as a NULLABLE pointer and applies it only when present:

            public := p.BoolPtr("public")
            ...
            if public != nil { pls.Public = *public }

        Hence the second write below. Navidrome's own Jellyfin adapter documents
        the same constraint: *"Create takes no visibility, so a requested one
        costs a second write."*

        ``public`` is still SENT on the create, because other Subsonic servers
        may honour it; Navidrome ignoring it is harmless.
        """
        try:
            params: dict[str, Any] = {
                "name": str(name or ""),
                "public": "true" if public else "false",
            }
            _ids = [str(s) for s in (song_ids or []) if str(s or "").strip()]
            if _ids:
                params["songId"] = _ids
            data = self._post_subsonic_response("createPlaylist", timeout=120, **params)

            # The second write. The create response is the only place the new
            # playlist's id appears, and only a REAL create has one — a deferred
            # or failed create carries no ``playlist`` object, so this correctly
            # does nothing rather than inventing an id to write to.
            _pid = str(((data or {}).get("playlist") or {}).get("id") or "").strip()
            if _pid and (data or {}).get("status") == "ok":
                if public and self.update_playlist_public(_pid, True):
                    data["public"] = True
                else:
                    # Not fatal — the playlist exists and holds the right tracks,
                    # so the create is still a success. Reporting it plainly is
                    # what stops a private playlist passing for a public one.
                    data["public"] = False
                    if public:
                        logger.warning(
                            "Playlist created but could not be made public",
                            name=name,
                            playlist_id=_pid,
                        )
            return data
        except Exception as exc:
            logger.error("Failed to create playlist", name=name, error=str(exc))
            return {}

    # ------------------------------------------------------------------
    # Additional Standard Endpoints (Scrobble, GetStarred, etc)
    # ------------------------------------------------------------------
    def get_artist_info(self, artist_id: str) -> dict[str, Any]:
        empty = {"biography": "", "similarArtist": [], "musicBrainzId": "", "lastFmUrl": ""}
        try:
            data = self._get_subsonic_response("getArtistInfo2", timeout=30, id=artist_id)
            info = data.get("artistInfo2", {}) or {}
            return {
                "biography": info.get("biography", "") or "",
                "similarArtist": info.get("similarArtist", []) or [],
                "musicBrainzId": info.get("musicBrainzId", "") or "",
                "lastFmUrl": info.get("lastFmUrl", "") or "",
            }
        except Exception as exc:
            logger.debug("Failed to fetch artist info", artist_id=artist_id, error=str(exc))
            return empty

    def get_starred_items(self) -> dict[str, list[dict[str, Any]]]:
        try:
            data = self._get_subsonic_response("getStarred2", timeout=60)
            starred = data.get("starred2", {}) or {}
            return {
                "tracks": starred.get("song", []) or [],
                "albums": starred.get("album", []) or [],
                "artists": starred.get("artist", []) or [],
            }
        except Exception as exc:
            logger.debug("getStarred2 failed, falling back to getStarred", error=str(exc))

        try:
            data = self._get_subsonic_response("getStarred", timeout=60)
            starred = data.get("starred", {}) or {}
            return {
                "tracks": starred.get("song", []) or [],
                "albums": starred.get("album", []) or [],
                "artists": starred.get("artist", []) or [],
            }
        except Exception as exc:
            logger.error("Failed to fetch starred items", error=str(exc))
            return {"tracks": [], "albums": [], "artists": []}

    def star_track(self, track_id: str) -> bool:
        try:
            data = self._get_subsonic_response("star", timeout=30, id=track_id)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to star track", track_id=track_id, error=str(exc))
            return False

    def unstar_track(self, track_id: str) -> bool:
        try:
            data = self._get_subsonic_response("unstar", timeout=30, id=track_id)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to unstar track", track_id=track_id, error=str(exc))
            return False

    #: Subsonic's ``star``/``unstar`` take a DIFFERENT parameter per kind:
    #: ``id`` for a song, ``albumId`` for an album, ``artistId`` for an artist.
    #: Passing ``id=<album id>`` is accepted by the server and stars NOTHING,
    #: so the parameter name is part of the call, not a detail.
    _STAR_PARAM_BY_KIND = {"track": "id", "song": "id", "album": "albumId", "artist": "artistId"}

    def star_entity(self, entity_type: str, navidrome_id: str) -> bool:
        """Star a track/album/artist by its Navidrome id.

        One method rather than four wrappers: the only thing that varies is the
        parameter NAME (see :data:`_STAR_PARAM_BY_KIND`), and a wrong one fails
        silently.
        """
        param = self._STAR_PARAM_BY_KIND.get(str(entity_type or "").strip().lower())
        if not param or not navidrome_id:
            logger.warning("star_entity: unsupported kind or empty id",
                           entity_type=entity_type, navidrome_id=navidrome_id)
            return False
        try:
            data = self._get_subsonic_response(
                "star", timeout=30, **{param: navidrome_id}
            )
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to star entity", entity_type=entity_type,
                         navidrome_id=navidrome_id, error=str(exc))
            return False

    def unstar_entity(self, entity_type: str, navidrome_id: str) -> bool:
        """Un-star a track/album/artist by its Navidrome id."""
        param = self._STAR_PARAM_BY_KIND.get(str(entity_type or "").strip().lower())
        if not param or not navidrome_id:
            logger.warning("unstar_entity: unsupported kind or empty id",
                           entity_type=entity_type, navidrome_id=navidrome_id)
            return False
        try:
            data = self._get_subsonic_response(
                "unstar", timeout=30, **{param: navidrome_id}
            )
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to unstar entity", entity_type=entity_type,
                         navidrome_id=navidrome_id, error=str(exc))
            return False

    def start_scan(self, full_scan: bool = False) -> bool:
        """Start a Navidrome library scan.

        ``full_scan`` asks Navidrome to ignore its mtime cache and re-read every
        file. Use it only for recovery (stale/missing IDs after a rebuild); a
        normal scan already picks up changed files.
        """
        try:
            params: dict[str, Any] = {}
            if full_scan:
                params["fullScan"] = "true"
            data = self._get_subsonic_response("startScan", timeout=10, **params)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to start Navidrome scan", error=str(exc))
            return False

    def get_scan_status(self, *, timeout: int = 30) -> dict[str, Any]:
        """Read Navidrome's scan state.

        ``timeout`` is 30s, not 10: while Navidrome is scanning, its own SQLite
        is busy and ``getScanStatus`` can take far longer than a normal read. A
        10s timeout made a *busy* server look *unreachable*, and the import then
        deferred every artist. A timeout is reported separately so the caller
        can treat it as "still busy", not "down".
        """
        try:
            data = self._get_subsonic_response(
                "getScanStatus", timeout=timeout, retries=0
            )
            scan_status = data.get("scanStatus", {}) or {}
            return {
                "success": True,
                "scanning": scan_status.get("scanning", False),
                "count": scan_status.get("count", 0),
                "lastScan": scan_status.get("lastScan"),
                "folderCount": scan_status.get("folderCount"),
                "scanType": scan_status.get("scanType") or "",
            }
        except Exception as exc:
            _text = str(exc).lower()
            _is_timeout = (
                "timeout" in type(exc).__name__.lower()
                or "timed out" in _text
                or "readtimeout" in _text
            )
            logger.warning(
                "Failed to get Navidrome scan status",
                error=str(exc),
                timeout=_is_timeout,
            )
            return {"success": False, "error": str(exc), "timeout": _is_timeout}

    def trigger_and_wait_for_scan(
        self,
        *,
        poll_interval_seconds: float = 10.0,
        max_wait_seconds: float = 1800.0,
        full_scan: bool = False,
        latest_write_epoch: float | None = None,
        reuse_recent_seconds: float = 0.0,
    ) -> bool:
        """Trigger a Navidrome library rescan and WAIT for verifiable completion.

        Navidrome's ``startScan`` is asynchronous — it returns immediately
        while the scan runs in the background — and it is REJECTED
        (``ErrAlreadyScanning``) when another scan is already running.

        Correctness contract (why ``lastScan``, not ``scanning``):

        * Phase 1 DRAINS any scan already in progress.  Waiting for
          ``scanning == False`` alone is ambiguous: Navidrome's own handler
          only waits ~3s for the scanner goroutine to start (then logs
          "response may be stale"), so the flag can read False *before* our
          scan has begun — the old implementation returned "complete" right
          there and the caller then imported STALE rows.
        * Phase 2 records ``lastScan`` AFTER the drain and waits until it
          CHANGES.  Any scan completing after that observation must also have
          STARTED after it, which — combined with the drain — guarantees the
          scan saw every file tag Popularr wrote before requesting it.

        Returns True only when a scan is verified to have completed after
        the request; False on timeout, ``startScan`` failure, or API failure.
        Callers that proceed despite False may read stale Navidrome data.
        """
        import time as _time

        try:
            deadline = _time.time() + max_wait_seconds

            # ── Phase 1: drain — wait out any scan already running ────────
            baseline_last_scan: Any = None
            consecutive_status_failures = 0
            while True:
                try:
                    status = self.get_scan_status()
                except Exception as exc:
                    logger.warning(
                        "Navidrome getScanStatus failed while draining",
                        error=str(exc),
                    )
                    status = {}
                if status.get("success"):
                    consecutive_status_failures = 0
                    baseline_last_scan = status.get("lastScan")
                    if not status.get("scanning"):
                        break
                    scan_type = str(status.get("scanType") or "").strip().lower()
                    if scan_type == "quick-selective":
                        logger.info(
                            "Navidrome quick-selective watcher scan in progress "
                            "— deferring rescan without waiting",
                            last_scan=status.get("lastScan"),
                            scan_type=status.get("scanType"),
                        )
                        return False
                else:
                    # ⚠️ A TIMEOUT IS NOT A DEAD SERVER. While Navidrome scans,
                    # its SQLite is busy and getScanStatus can exceed the read
                    # timeout. Counting those as "unreachable" aborted the wait
                    # after three polls (~under a minute) and deferred the whole
                    # import. Only a real connection/API failure is fast-failed.
                    if status.get("timeout"):
                        logger.debug(
                            "Navidrome getScanStatus timed out while draining "
                            "— server busy, still waiting"
                        )
                    else:
                        consecutive_status_failures += 1
                        if consecutive_status_failures >= 3:
                            logger.warning(
                                "Navidrome getScanStatus unreachable — remote sync not verified"
                            )
                            return False
                if _time.time() >= deadline:
                    logger.warning(
                        "Navidrome still scanning when trying to trigger a rescan — giving up",
                        max_wait_seconds=max_wait_seconds,
                    )
                    return False
                _time.sleep(poll_interval_seconds)

            # Only pass the new keyword when it is needed: the drain/trigger
            # path is also driven by small client doubles and older subclasses.
            if _recent_scan_covers_write(
                baseline_last_scan,
                latest_write_epoch,
                reuse_recent_seconds,
            ):
                logger.info(
                    "Navidrome scan is recent and covers the latest local write "
                    "— skipping forced rescan",
                    last_scan=baseline_last_scan,
                    latest_write_epoch=latest_write_epoch,
                    grace_seconds=reuse_recent_seconds,
                )
                return True
            started = (
                self.start_scan(full_scan=True)
                if full_scan
                else self.start_scan()
            )
            if not started:
                logger.warning("Navidrome startScan failed — remote sync not verified")
                return False

            # ── Phase 2: wait for lastScan to advance past the baseline ───
            consecutive_status_failures = 0
            saw_scanning = False
            while _time.time() < deadline:
                try:
                    status = self.get_scan_status()
                except Exception as exc:
                    logger.warning(
                        "Navidrome getScanStatus failed during wait",
                        error=str(exc),
                    )
                    status = {}
                if status.get("success"):
                    consecutive_status_failures = 0
                    current_last_scan = status.get("lastScan")
                    if status.get("scanning"):
                        saw_scanning = True
                    if (
                        current_last_scan is not None
                        and baseline_last_scan is not None
                        and str(current_last_scan) != str(baseline_last_scan)
                    ) or (
                        # Baseline had no lastScan (never scanned) and the
                        # server now reports one — a scan completed.
                        current_last_scan is not None
                        and baseline_last_scan is None
                    ):
                        logger.info(
                            "Navidrome remote scan complete",
                            count=status.get("count"),
                            last_scan=current_last_scan,
                        )
                        return True
                    if (
                        current_last_scan is None
                        and baseline_last_scan is None
                        and saw_scanning
                        and not status.get("scanning")
                    ):
                        # Server exposes no lastScan at all — fall back to
                        # observing the scan run (True→False).  Requiring
                        # ``saw_scanning`` prevents the old race where
                        # ``scanning`` was still False BECAUSE THE SCAN HAD
                        # NOT STARTED YET; without a lastScan to verify
                        # against, prefer reporting "unverified" (False) over
                        # a false success.
                        return True
                else:
                    if status.get("timeout"):
                        logger.debug(
                            "Navidrome getScanStatus timed out mid-scan "
                            "— server busy, still waiting"
                        )
                    else:
                        consecutive_status_failures += 1
                        if consecutive_status_failures >= 3:
                            logger.warning(
                                "Navidrome getScanStatus unreachable mid-scan — remote sync not verified"
                            )
                            return False
                _time.sleep(poll_interval_seconds)

            logger.warning(
                "Navidrome remote scan did not finish within timeout — "
                "lastScan never advanced past the baseline",
                max_wait_seconds=max_wait_seconds,
                baseline_last_scan=baseline_last_scan,
            )
            return False
        except Exception as exc:
            logger.warning("Navidrome trigger_and_wait_for_scan failed", error=str(exc))
            return False

    def ping(self) -> bool:
        try:
            data = self._get_subsonic_response("ping", timeout=10)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.debug("Navidrome ping failed", error=str(exc))
            return False

    def set_rating_status(self, track_id: str, rating: int) -> str:
        """Push one rating and CLASSIFY the outcome.

        Returns ``"ok"``, ``"not_found"``, ``"deferred"``, ``"auth"`` or
        ``"failed"``.

        ⭐ Subsonic code 70 ("data not found") for ``setRating`` means the song
        id does not exist in Navidrome — a STALE ID (renamed/moved file, or
        Navidrome re-encoded ids on 0.64), not an outage and not a credential
        problem. The caller must skip it, keep syncing the album's other tracks,
        and let a Navidrome import re-adopt the id. Counting it as a failure
        aborted the whole artist after three tracks and reported "Navidrome
        unreachable? check credentials" for a perfectly healthy server.

        ⭐ ``"deferred"`` — the IMPORT GATE skipped this request.
        ``_get_subsonic_response`` returns ``{}`` (no ``status``, no ``error``)
        while a Navidrome import is running, so the call never reached the
        server. That empty dict used to fall through to ``"failed"`` with
        ``code=None message=None``, and three of them aborted the artist with
        "Navidrome unreachable?" — the reported warning, produced against a
        perfectly healthy server purely because an import happened to be
        running. Deferral is EXPECTED and retryable; it must not count as a
        failure nor trip the consecutive-failure breaker.
        """
        def _gate_deferred() -> bool:
            check = getattr(self, "_defer_for_import", None)
            if not callable(check):
                return False
            try:
                return bool(check("setRating"))
            except Exception:
                return False

        has_gate = callable(getattr(self, "_defer_for_import", None))
        if has_gate and _gate_deferred():
            logger.debug(
                "Navidrome setRating deferred (import running) — will retry",
                track_id=track_id,
                rating=rating,
                username=self.username or None,
            )
            return "deferred"

        try:
            rating = max(0, min(5, int(rating)))
            data = self._get_subsonic_response(
                "setRating", timeout=15, id=track_id, rating=rating
            )
            if data.get("status") == "ok":
                return "ok"
            # An EMPTY response can mean either the IMPORT GATE skipped it
            # (deferred) or the HTTP request failed/timed out (raw helper returns
            # {} after its own warning). Only the gate check above can prove a
            # deferral on a real client; treating every empty response as
            # deferred made Navidrome timeouts retry forever as "import
            # running" without ever counting an attempt or backing off.
            if not data:
                if has_gate and _gate_deferred():
                    logger.debug(
                        "Navidrome setRating deferred (import running) — will retry",
                        track_id=track_id,
                        rating=rating,
                        username=self.username or None,
                    )
                    return "deferred"
                if has_gate:
                    logger.debug(
                        "Navidrome setRating returned no response (transport failure)",
                        track_id=track_id,
                        rating=rating,
                        username=self.username or None,
                    )
                    return "failed"
                # A stub/alternate client without the import gate: preserve the
                # historical empty-response-means-deferred contract.
                logger.debug(
                    "Navidrome setRating deferred (import running) — will retry",
                    track_id=track_id,
                    rating=rating,
                    username=self.username or None,
                )
                return "deferred"
            error = data.get("error") or {}
            code = error.get("code")
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                code_int = None
            if code_int == 70:
                # Routine stale id: ONE low-noise line, not a per-user warning.
                logger.debug(
                    "Navidrome does not know this song id — stale id, rating skipped",
                    track_id=track_id,
                    rating=rating,
                    username=self.username or None,
                )
                return "not_found"
            if code_int in _SUBSONIC_AUTH_ERROR_CODES:
                logger.warning(
                    "Navidrome rejected setRating (credentials)",
                    track_id=track_id,
                    rating=rating,
                    code=code,
                    message=error.get("message"),
                    username=self.username or None,
                )
                return "auth"
            logger.warning(
                "Navidrome rejected setRating",
                track_id=track_id,
                rating=rating,
                code=code,
                message=error.get("message"),
                username=self.username or None,
            )
            return "failed"
        except Exception as exc:
            logger.error(
                "Failed to set rating for track",
                track_id=track_id,
                username=self.username or None,
                error=str(exc),
            )
            return "failed"

    def set_rating(self, track_id: str, rating: int) -> bool:
        return self.set_rating_status(track_id, rating) == "ok"

    def scrobble(self, track_id: str, time_stamp: int | None = None, submission: bool = True) -> bool:
        try:
            params: dict[str, Any] = {"id": track_id, "submission": str(submission).lower()}
            if time_stamp is not None:
                params["time"] = time_stamp
            data = self._get_subsonic_response("scrobble", timeout=15, **params)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.error("Failed to scrobble track", track_id=track_id, error=str(exc))
            return False

    def search(self, query: str, artist_count: int = 5, album_count: int = 5, song_count: int = 20) -> dict[str, list[dict[str, Any]]]:
        try:
            data = self._get_subsonic_response(
                "search3",
                timeout=30,
                query=query,
                artistCount=artist_count,
                albumCount=album_count,
                songCount=song_count,
                **self._music_folder_params(),
            )
            result = data.get("searchResult3", {}) or {}
            return {
                "artists": result.get("artist", []) or [],
                "albums": result.get("album", []) or [],
                "songs": result.get("song", []) or [],
            }
        except Exception as exc:
            logger.error("Failed to search Navidrome", query=query[:50], error=str(exc))
            return {"artists": [], "albums": [], "songs": []}

    def get_genres(self) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getGenres", timeout=15)
            return data.get("genres", {}).get("genre", []) or []
        except Exception as exc:
            logger.error("Failed to fetch genres", error=str(exc))
            return []

    def get_random_songs(self, size: int = 50, genre: str | None = None) -> list[dict[str, Any]]:
        try:
            params: dict[str, Any] = {"size": max(1, min(500, int(size)))}
            if genre:
                params["genre"] = genre
            data = self._get_subsonic_response("getRandomSongs", timeout=30, **params)
            return data.get("randomSongs", {}).get("song", []) or []
        except Exception as exc:
            logger.error("Failed to fetch random songs", error=str(exc))
            return []

    def get_cover_art_url(self, track_or_album_id: str, size: int = 300) -> str:
        params = self._build_params(id=track_or_album_id, size=size)
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        return f"{self.base_url}/rest/getCoverArt?{qs}"

    def get_cover_art_bytes(self, track_or_album_id: str, size: int = 600) -> bytes | None:
        self.last_cover_art_error = False
        try:
            url = self.get_cover_art_url(track_or_album_id, size=size)
            resp = self.session.get(url, timeout=15)
            if resp.status_code != 200:
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    self.last_cover_art_error = True
                return None
            content_type = resp.headers.get("content-type", "")
            if content_type and not content_type.startswith("image/"):
                return None
            return resp.content or None
        except Exception as exc:
            self.last_cover_art_error = True
            logger.debug("Failed to fetch cover art bytes", track_or_album_id=track_or_album_id, error=str(exc))
            return None

    def get_stream_url(self, song_id: str, max_bitrate: int | None = None) -> str:
        params = self._build_params(id=song_id)
        if max_bitrate:
            params["maxBitRate"] = max_bitrate
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        return f"{self.base_url}/rest/stream?{qs}"

    def get_supported_extensions(self) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getOpenSubsonicExtensions", timeout=10)
            return data.get("openSubsonicExtensions", {}).get("extension", []) or []
        except Exception as exc:
            logger.debug("Could not query OpenSubsonic extensions", error=str(exc))
            return []

    def supports_opensubsonic(self) -> bool:
        exts = self.get_supported_extensions()
        return len(exts) > 0

    # ------------------------------------------------------------------
    # OpenSubsonic / Subsonic discovery and enrichment
    # ------------------------------------------------------------------
    def get_music_folders(self) -> list[dict[str, Any]]:
        """Libraries the authenticated account can see (getMusicFolders)."""
        try:
            data = self._get_subsonic_response("getMusicFolders", timeout=15)
            return data.get("musicFolders", {}).get("musicFolder", []) or []
        except Exception as exc:
            logger.debug("Failed to fetch Navidrome music folders", error=str(exc))
            return []

    def get_lyrics_for_song(
        self,
        song_id: str,
        *,
        artist: str = "",
        title: str = "",
    ) -> dict[str, str]:
        """Lyrics for one song, Navidrome-first.

        Prefers OpenSubsonic ``getLyricsBySongId`` (structured, may be synced),
        then legacy ``getLyrics`` (artist+title). Returns
        ``{"plain", "synced", "source"}``; both values empty when none.
        """
        def _from_structured(entries: list[dict[str, Any]]) -> dict[str, str]:
            best_plain = ""
            best_synced = ""
            for entry in entries or []:
                lines = entry.get("line") or []
                values = [
                    str(line.get("value") or "")
                    for line in lines
                    if isinstance(line, dict) and str(line.get("value") or "")
                ]
                plain = "\n".join(values)
                synced = ""
                if entry.get("synced"):
                    parts: list[str] = []
                    for line in lines:
                        if not isinstance(line, dict):
                            continue
                        value = str(line.get("value") or "")
                        if not value:
                            continue
                        start = line.get("start")
                        if start is None:
                            parts.append(value)
                            continue
                        # OpenSubsonic ``start`` is MILLISECONDS; LRC uses
                        # centiseconds.
                        total_cs = int(round(float(start) / 10.0))
                        minutes, rem = divmod(total_cs, 6000)
                        seconds, centis = divmod(rem, 100)
                        parts.append(f"[{minutes:02d}:{seconds:02d}.{centis:02d}]{value}")
                    synced = "\n".join(parts)
                if synced and not best_synced:
                    best_synced = synced
                    best_plain = best_plain or plain
                if plain and not best_plain:
                    best_plain = plain
            return {"plain": best_plain, "synced": best_synced}

        try:
            data = self._get_subsonic_response(
                "getLyricsBySongId", timeout=15, id=song_id
            )
            entries = (data.get("lyricsList") or {}).get("structuredLyrics") or []
            parsed = _from_structured(entries)
            if parsed["plain"] or parsed["synced"]:
                return {**parsed, "source": "navidrome"}
        except Exception as exc:
            logger.debug("Navidrome structured lyrics unavailable", song_id=song_id, error=str(exc))

        try:
            params: dict[str, Any] = {}
            if artist:
                params["artist"] = artist
            if title:
                params["title"] = title
            if params:
                data = self._get_subsonic_response("getLyrics", timeout=15, **params)
                value = str((data.get("lyrics") or {}).get("value") or "").strip()
                if value:
                    return {"plain": value, "synced": "", "source": "navidrome"}
        except Exception as exc:
            logger.debug("Navidrome legacy lyrics unavailable", song_id=song_id, error=str(exc))
        return {"plain": "", "synced": "", "source": ""}

    def get_artist_info2(self, artist_id: str) -> dict[str, Any]:
        try:
            data = self._get_subsonic_response(
                "getArtistInfo2", timeout=20, id=artist_id
            )
            return data.get("artistInfo2", {}) or {}
        except Exception as exc:
            logger.debug("Navidrome artist info unavailable", artist_id=artist_id, error=str(exc))
            return {}

    def get_album_info2(self, album_id: str) -> dict[str, Any]:
        try:
            data = self._get_subsonic_response(
                "getAlbumInfo2", timeout=20, id=album_id
            )
            return data.get("albumInfo", {}) or {}
        except Exception as exc:
            logger.debug("Navidrome album info unavailable", album_id=album_id, error=str(exc))
            return {}

    def get_similar_songs2(self, artist_id: str, count: int = 20) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response(
                "getSimilarSongs2", timeout=20, id=artist_id, count=count
            )
            return data.get("similarSongs2", {}).get("song", []) or []
        except Exception as exc:
            logger.debug("Navidrome similar songs unavailable", artist_id=artist_id, error=str(exc))
            return []

    def get_top_songs(self, artist: str, count: int = 50) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response(
                "getTopSongs", timeout=20, artist=artist, count=count
            )
            return data.get("topSongs", {}).get("song", []) or []
        except Exception as exc:
            logger.debug("Navidrome top songs unavailable", artist=artist, error=str(exc))
            return []

    def get_now_playing(self) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getNowPlaying", timeout=15)
            return data.get("nowPlaying", {}).get("entry", []) or []
        except Exception as exc:
            logger.debug("Navidrome now-playing unavailable", error=str(exc))
            return []

    def get_play_queue(self) -> dict[str, Any]:
        try:
            data = self._get_subsonic_response("getPlayQueue", timeout=15)
            queue = data.get("playQueue", {}) or {}
            if isinstance(queue, dict):
                return queue
            return {}
        except Exception as exc:
            logger.debug("Navidrome play queue unavailable", error=str(exc))
            return {}

    def save_play_queue(
        self,
        song_ids: list[str],
        *,
        current: str | None = None,
        position_ms: int | None = None,
    ) -> bool:
        # Subsonic takes the song ids as REPEATED ``id`` parameters.
        params: dict[str, Any] = {"id": list(song_ids or [])}
        if current:
            params["current"] = current
        if position_ms is not None:
            params["position"] = int(position_ms)
        try:
            data = self._get_subsonic_response("savePlayQueue", timeout=15, **params)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.debug("Navidrome play queue save failed", error=str(exc))
            return False

    def get_bookmarks(self) -> list[dict[str, Any]]:
        try:
            data = self._get_subsonic_response("getBookmarks", timeout=15)
            return data.get("bookmarks", {}).get("bookmark", []) or []
        except Exception as exc:
            logger.debug("Navidrome bookmarks unavailable", error=str(exc))
            return []

    def create_bookmark(self, song_id: str, position_ms: int, comment: str = "") -> bool:
        params: dict[str, Any] = {"id": song_id, "position": int(position_ms)}
        if comment:
            params["comment"] = comment
        try:
            data = self._get_subsonic_response("createBookmark", timeout=15, **params)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.debug("Navidrome bookmark create failed", song_id=song_id, error=str(exc))
            return False

    def delete_bookmark(self, song_id: str) -> bool:
        try:
            data = self._get_subsonic_response("deleteBookmark", timeout=15, id=song_id)
            return data.get("status") == "ok"
        except Exception as exc:
            logger.debug("Navidrome bookmark delete failed", song_id=song_id, error=str(exc))
            return False

    # ------------------------------------------------------------------
    # Compatibility forwarding methods
    # ------------------------------------------------------------------
    def build_artist_index(self) -> dict[str, dict[str, Any]]:
        from services.scanning.navidrome_service import build_artist_index
        return build_artist_index(self)

    def get_library_stats(self) -> dict[str, int]:
        from services.scanning.navidrome_service import get_library_stats
        return get_library_stats(self)

    def extract_track_metadata(self, track: dict[str, Any]) -> dict[str, Any]:
        from services.scanning.metadata_extractor import extract_track_metadata
        return extract_track_metadata(track, get_song=self.get_song)
