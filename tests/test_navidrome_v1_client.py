"""Navidrome API v1 client follows the published OpenAPI contract.

Pinned here: base path, bearer grant auth, capability discovery, RFC 9457
problem+json error codes, offset/limit pagination, ETag revalidation, and the
"enums are open" rule (unknown modules/codes are accepted, never rejected).
"""

from __future__ import annotations

import pytest

from api_clients.navidrome_v1 import NavidromeV1Client, NavidromeV1Error


class _Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self.content = b"x" if body is not None else b""

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class _Session:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append(
            {"method": method, "url": url, "params": params, "json": json, "headers": headers}
        )
        return self._handler(method, url, params, json, headers)


def _client(handler) -> tuple[NavidromeV1Client, _Session]:
    session = _Session(handler)
    client = NavidromeV1Client(
        "http://navidrome:4533", "u", "p", http_session=session, client_version="1.2.3"
    )
    return client, session


class TestSpecShape:
    def test_base_path_is_api_v1(self):
        client, _ = _client(lambda *a: _Resp())
        assert client._url("/server") == "http://navidrome:4533/api/v1/server"
        assert client._url("server") == "http://navidrome:4533/api/v1/server"

    def test_server_discovery_is_unauthenticated(self):
        client, session = _client(
            lambda *a: _Resp(body={"name": "nav", "serverVersion": "0.64.0",
                                   "specVersion": "1.0.0", "setupRequired": False,
                                   "loginMethods": {"password": {}}})
        )
        info = client.get_server()
        assert info["serverVersion"] == "0.64.0"
        assert "Authorization" not in session.calls[0]["headers"]

    def test_login_sends_required_client_and_then_uses_bearer(self):
        def handler(method, url, params, body, headers):
            if url.endswith("/auth/login"):
                assert body["username"] == "u" and body["password"] == "p"
                assert body["client"] == "popularr"
                assert body["clientVersion"] == "1.2.3"
                return _Resp(body={"secret": "s3cret", "grant": {}, "user": {}})
            return _Resp(body={"core": {"version": 1}})

        client, session = _client(handler)
        client.login()
        assert client.secret == "s3cret"
        client.get_capabilities()
        assert session.calls[1]["headers"]["Authorization"] == "Bearer s3cret"

    def test_unknown_capability_modules_are_accepted(self):
        client, _ = _client(
            lambda *a: _Resp(body={"core": {"version": 1}, "future_module": {"version": 2}})
        )
        client.secret = "x"
        caps = client.get_capabilities()
        assert "future_module" in caps
        assert client.has_capability("future_module") is True


class TestProblemErrors:
    def test_a_problem_report_raises_with_its_code(self):
        client, _ = _client(
            lambda *a: _Resp(status=401, body={"title": "Missing", "status": 401,
                                               "code": "unauthorized"})
        )
        client.secret = "x"
        with pytest.raises(NavidromeV1Error) as exc:
            client.get_capabilities()
        assert exc.value.status == 401
        assert exc.value.code == "unauthorized"
        assert exc.value.title == "Missing"

    def test_an_unknown_error_code_is_preserved(self):
        client, _ = _client(
            lambda *a: _Resp(status=400, body={"title": "x", "status": 400,
                                               "code": "brand_new_code"})
        )
        with pytest.raises(NavidromeV1Error) as exc:
            client.get_server()
        assert exc.value.code == "brand_new_code"

    def test_a_405_carries_the_allow_header(self):
        client, _ = _client(
            lambda *a: _Resp(status=405, body={"code": "method_not_allowed"},
                             headers={"Allow": "GET, HEAD"})
        )
        with pytest.raises(NavidromeV1Error) as exc:
            client.get_server()
        assert exc.value.allowed == "GET, HEAD"


class TestPagination:
    def test_offset_limit_and_total(self):
        def handler(method, url, params, body, headers):
            offset = params["offset"]
            if offset == 0:
                return _Resp(body={"items": [{"id": 1}, {"id": 2}], "total": 3,
                                   "offset": 0, "limit": 2})
            return _Resp(body={"items": [{"id": 3}], "total": 3,
                               "offset": 2, "limit": 2})

        client, session = _client(handler)
        client.secret = "x"
        grants = list(client.paginate("/auth/grants", page_size=2))
        assert [g["id"] for g in grants] == [1, 2, 3]
        assert session.calls[0]["params"]["limit"] == 2
        assert session.calls[1]["params"]["offset"] == 2

    def test_page_size_is_clamped_to_the_spec_maximum(self):
        client, session = _client(lambda *a: _Resp(body={"items": [], "total": 0}))
        client.secret = "x"
        list(client.paginate("/auth/grants", page_size=99999))
        assert session.calls[0]["params"]["limit"] == NavidromeV1Client.MAX_LIMIT


class TestEtagRevalidation:
    def test_a_304_returns_none_and_sends_if_none_match(self):
        client, session = _client(lambda *a: _Resp(status=304))
        assert client.get_openapi_json(etag='"abc"') is None
        assert session.calls[0]["headers"]["If-None-Match"] == '"abc"'
