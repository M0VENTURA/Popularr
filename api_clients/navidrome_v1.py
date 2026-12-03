"""Navidrome API v1 client (``/api/v1``) — spec-first, additive within v1.

This is NOT the legacy Web-UI ``/api/*`` surface that Navidrome's own UI uses
(native token in ``X-ND-Authorization``). That older surface is tightly coupled
to the UI; API v1 is the documented, discoverable integration contract. The
only remaining legacy use in this codebase is the playlist-artwork upload
(``navidrome.py``), which v1 does not expose.

Spec rules encoded here (from the published OpenAPI 3.0 document):

* base path ``/api/v1``;
* capability discovery via ``GET /capabilities`` — never version sniffing;
* auth is a grant secret as ``Authorization: Bearer <secret>``; a grant is
  obtained from ``POST /auth/login`` (required ``username``/``password``/
  ``client``) and returned as ``secret``;
* errors are RFC 9457 ``application/problem+json``; clients switch on ``code``;
* pagination is ``offset``/``limit`` (default 100, max 2000);
* ``HEAD`` is accepted wherever ``GET`` is, and a 405 lists ``Allow``;
* the OpenAPI document supports ``ETag`` / ``If-None-Match`` (304);
* enums are OPEN — new values must be accepted, never rejected. Nothing here
  validates an enum value, so unknown scopes/codes/modules pass through.

The module list this version implements (``CoreCapability``,
``PasswordCapability``, ``GrantsCapability``) currently contains NO catalogue
module — there is no songs/albums/artists/playlists resource in v1 yet. Use
``has_capability`` before relying on a module; the catalogue import stays on the
Subsonic adapter until a catalogue capability is published.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Iterator

import structlog

from api_clients.http_utils import create_retry_client

logger = structlog.get_logger(__name__)

_SLOW_CALL_SECONDS = 5.0

#: Status → the ``code`` used when a server returns a non-problem body.
_DEFAULT_CODES: dict[int, str] = {
    400: "validation",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    429: "rate_limited",
    500: "internal",
    503: "unavailable",
}


class NavidromeV1Error(Exception):
    """An API v1 failure. Switch on ``code``; enums are open."""

    def __init__(
        self,
        *,
        status: int,
        code: str,
        title: str = "",
        detail: str = "",
        reference_id: str = "",
        errors: list[dict[str, Any]] | None = None,
        allowed: str | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail
        self.reference_id = reference_id
        self.errors = errors or []
        self.allowed = allowed
        super().__init__(
            f"Navidrome API v1 {status} {code}"
            + (f": {title}" if title else "")
            + (f" — {detail}" if detail else "")
        )


def _normalize_base(url: str) -> str:
    text = str(url or "").strip().rstrip("/")
    if text and not text.lower().startswith(("http://", "https://")):
        text = "http://" + text
    return text


class NavidromeV1Client:
    """Spec-conformant client for Navidrome's documented API v1."""

    API_ROOT = "/api/v1"
    MAX_LIMIT = 2000

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        http_session: Any = None,
        client_name: str = "popularr",
        client_version: str = "",
        timeout: float = 30.0,
    ) -> None:
        self.base_url = _normalize_base(base_url)
        self.username = username or ""
        self.password = password or ""
        self.client_name = (client_name or "popularr")[:64]
        self.client_version = (client_version or "")[:32]
        self.timeout = timeout
        self.session = http_session or create_retry_client(
            retries=1, backoff=0.5, status_forcelist=(429, 502, 503, 504), timeout=timeout
        )
        #: Bearer grant secret. Set by ``login()``; sent on every authed call.
        self.secret = ""
        self._stats: dict[str, dict[str, float]] = {}
        self._stats_lock = threading.Lock()

    # ------------------------------------------------------------------
    # URL / headers / call stats
    # ------------------------------------------------------------------
    def _url(self, path: str) -> str:
        clean = "/" + str(path or "").lstrip("/")
        return f"{self.base_url}{self.API_ROOT}{clean}"

    def _headers(self, auth: bool, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if auth and self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        if extra:
            headers.update(extra)
        return headers

    def _record(self, method: str, path: str, elapsed_s: float, ok: bool) -> None:
        key = f"{method} {path}"
        with self._stats_lock:
            row = self._stats.get(key)
            if row is None:
                row = {"calls": 0.0, "ok": 0.0, "failed": 0.0, "total_s": 0.0, "max_s": 0.0}
                self._stats[key] = row
            row["calls"] += 1.0
            row["total_s"] += elapsed_s
            if elapsed_s > row["max_s"]:
                row["max_s"] = elapsed_s
            row["ok" if ok else "failed"] += 1.0
        if elapsed_s >= _SLOW_CALL_SECONDS:
            logger.debug("Slow Navidrome v1 call", method=method, path=path, elapsed_s=round(elapsed_s, 2))

    def get_api_call_stats(self) -> dict[str, dict[str, float]]:
        with self._stats_lock:
            return {key: dict(row) for key, row in self._stats.items()}

    def reset_api_call_stats(self) -> None:
        with self._stats_lock:
            self._stats.clear()

    def format_api_call_stats(self, *, top: int = 6) -> str:
        stats = self.get_api_call_stats()
        if not stats:
            return ""
        total_calls = sum(row["calls"] for row in stats.values())
        total_s = sum(row["total_s"] for row in stats.values())
        failed = sum(row["failed"] for row in stats.values())
        ordered = sorted(stats.items(), key=lambda item: item[1]["total_s"], reverse=True)
        parts = []
        for key, row in ordered[: max(1, top)]:
            calls = int(row["calls"])
            parts.append(
                f"{key} {calls}x {row['total_s']:.1f}s "
                f"(avg {(row['total_s'] / calls if calls else 0.0):.3f}s, "
                f"max {row['max_s']:.1f}s, {int(row['failed'])} failed)"
            )
        return (
            f"{int(total_calls)} call(s), {total_s:.1f}s total, {int(failed)} failed — "
            + "; ".join(parts)
        )

    # ------------------------------------------------------------------
    # Core request
    # ------------------------------------------------------------------
    def _problem_error(self, response: Any, *, allowed: str | None = None) -> NavidromeV1Error:
        status = int(getattr(response, "status_code", 0) or 0)
        problem: dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                problem = parsed
        except Exception:
            problem = {}
        code = str(problem.get("code") or "").strip() or _DEFAULT_CODES.get(status, "internal")
        errors = problem.get("errors")
        return NavidromeV1Error(
            status=status,
            code=code,
            title=str(problem.get("title") or ""),
            detail=str(problem.get("detail") or ""),
            reference_id=str(problem.get("referenceId") or ""),
            errors=errors if isinstance(errors, list) else None,
            allowed=allowed,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
        extra_headers: dict[str, str] | None = None,
        allow_304: bool = False,
    ) -> Any:
        started = time.monotonic()
        ok = False
        try:
            response = self.session.request(
                method,
                self._url(path),
                params=params,
                json=json_body,
                headers=self._headers(auth, extra_headers),
                timeout=self.timeout,
            )
            status = int(getattr(response, "status_code", 0) or 0)
            if allow_304 and status == 304:
                ok = True
                return None
            if status >= 400:
                allowed = None
                if status == 405:
                    try:
                        allowed = response.headers.get("Allow")
                    except Exception:
                        allowed = None
                raise self._problem_error(response, allowed=allowed)
            ok = True
            if status == 204:
                return {}
            body = getattr(response, "content", b"") or b""
            if not body:
                return {}
            try:
                return response.json()
            except Exception:
                return {}
        finally:
            self._record(method.upper(), "/" + str(path or "").lstrip("/"), time.monotonic() - started, ok)

    # ------------------------------------------------------------------
    # Discovery / auth (the only modules v1 currently implements)
    # ------------------------------------------------------------------
    def get_server(self) -> dict[str, Any]:
        """``GET /server`` — public description; no auth."""
        return self._request("GET", "/server", auth=False) or {}

    def login(self) -> dict[str, Any]:
        """``POST /auth/login`` → store the grant secret; send it as Bearer."""
        if not self.username or not self.password:
            raise NavidromeV1Error(status=401, code="unauthorized", title="missing credentials")
        body: dict[str, Any] = {
            "username": self.username,
            "password": self.password,
            "client": self.client_name,
        }
        if self.client_version:
            body["clientVersion"] = self.client_version
        data = self._request("POST", "/auth/login", json_body=body, auth=False) or {}
        secret = str(data.get("secret") or "").strip()
        if not secret:
            raise NavidromeV1Error(
                status=200, code="unauthorized", title="login response carried no secret"
            )
        self.secret = secret
        return data

    def logout(self) -> dict[str, Any]:
        """``POST /auth/logout`` — revoke the calling grant."""
        try:
            return self._request("POST", "/auth/logout") or {}
        finally:
            self.secret = ""

    def get_capabilities(self) -> dict[str, Any]:
        """``GET /capabilities`` — implemented modules. Unknown keys are kept."""
        return self._request("GET", "/capabilities") or {}

    def has_capability(self, module: str) -> bool:
        return bool(module) and module in self.get_capabilities()

    def get_openapi_json(self, etag: str | None = None) -> Any:
        """``GET /openapi.json`` with optional ``If-None-Match`` (None on 304)."""
        headers = {"If-None-Match": etag} if etag else None
        return self._request(
            "GET", "/openapi.json", auth=False, extra_headers=headers, allow_304=True
        )

    # ------------------------------------------------------------------
    # Pagination (offset/limit, max 2000)
    # ------------------------------------------------------------------
    def paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        page_size: int = 100,
        item_key: str = "items",
        max_pages: int = 10_000,
    ) -> Iterator[dict[str, Any]]:
        """Yield items using ``offset``/``limit``; stop on a short page/total."""
        size = min(max(1, int(page_size)), self.MAX_LIMIT)
        offset = 0
        for _ in range(max_pages):
            page = self._request(
                "GET", path, params={**(params or {}), "offset": offset, "limit": size}
            ) or {}
            items = page.get(item_key) or []
            if not isinstance(items, list):
                return
            for item in items:
                yield item
            total = page.get("total")
            offset += len(items)
            if not items or len(items) < size:
                return
            if isinstance(total, int) and offset >= total:
                return

    def list_grants(self, *, page_size: int = 100) -> list[dict[str, Any]]:
        return list(self.paginate("/auth/grants", page_size=page_size))
