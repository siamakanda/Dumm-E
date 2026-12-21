"""Portal client pagination (offline: _request is stubbed, no network)."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import timing
from portal import Portal, PortalContractError


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _stub(portal, monkeypatch, pages, key, calls):
    def fake_request(method, path, **kwargs):
        offset = kwargs["params"]["offset"]
        calls.append((path, kwargs["params"]))
        return _Response({key: pages.get(offset, [])})

    monkeypatch.setattr(portal, "_request", fake_request)


def test_page_size_uses_the_portal_max_of_500():
    assert Portal.PAGE_SIZE == 500


def test_list_decks_walks_every_page(monkeypatch):
    """The API returns 50 per page by default; a deck on page 3 must still be found."""
    size = Portal.PAGE_SIZE
    pages = {
        0: [{"id": i, "name": f"deck {i}"} for i in range(size)],
        size: [{"id": i, "name": f"deck {i}"} for i in range(size, size + 60)],
    }
    calls = []
    portal = Portal()
    _stub(portal, monkeypatch, pages, "rate-decks", calls)
    try:
        decks = portal.list_decks()
    finally:
        portal.session.close()

    ids = [d["deck_id"] for d in decks]
    assert len(decks) == size + 60
    assert ids[-1] == size + 59                 # the tail page is not lost
    assert [params["offset"] for _, params in calls] == [0, size]
    assert all(params["limit"] == Portal.PAGE_SIZE for _, params in calls)


def test_list_decks_stops_on_a_short_page(monkeypatch):
    calls = []
    portal = Portal()
    _stub(portal, monkeypatch, {0: [{"id": 1, "name": "only"}]}, "rate-decks", calls)
    try:
        decks = portal.list_decks()
    finally:
        portal.session.close()

    assert [d["deck_id"] for d in decks] == [1]
    assert len(calls) == 1


def test_a_server_that_caps_the_page_size_is_still_walked(monkeypatch):
    """The response's own ``limit`` proves a short page is not the end."""
    calls = []
    pages = {
        0: [{"id": i, "name": f"deck {i}"} for i in range(50)],
        50: [{"id": i, "name": f"deck {i}"} for i in range(50, 100)],
        100: [{"id": i, "name": f"deck {i}"} for i in range(100, 110)],
    }

    def fake_request(method, path, **kwargs):
        offset = kwargs["params"]["offset"]
        calls.append(offset)
        return _Response({"rate-decks": pages.get(offset, []), "limit": 50})

    portal = Portal()
    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        decks = portal.list_decks()
    finally:
        portal.session.close()

    assert len(decks) == 110
    assert calls == [0, 50, 100]


def test_list_trunks_paginates_and_keeps_carrier_filter(monkeypatch):
    pages = {0: [{"id": i, "name": f"trunk {i}", "rate_deck_id": None}
                 for i in range(Portal.PAGE_SIZE)]}
    calls = []
    portal = Portal()
    _stub(portal, monkeypatch, pages, "carrier-trunks", calls)
    try:
        trunks = portal.list_trunks(carrier_id=54)
    finally:
        portal.session.close()

    assert len(trunks) == Portal.PAGE_SIZE
    assert calls[0][1]["carrier_id"] == 54


# --------------------------------------------------------------------------- #
# transient-failure retry                                                     #
# --------------------------------------------------------------------------- #
class _Status:
    def __init__(self, code):
        self.status_code = code


def test_request_retries_transient_5xx(monkeypatch):
    portal = Portal()
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(url)
        return _Status(503 if len(calls) < 3 else 200)

    monkeypatch.setattr(portal.session, "request", fake_request)
    monkeypatch.setattr("portal.time.sleep", lambda *_: None)
    try:
        assert portal._request("GET", "rate-decks").status_code == 200
    finally:
        portal.session.close()
    assert len(calls) == 3


class _LoginResponse:
    def __init__(self, status, body=None, text="", headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._body


def test_login_retries_429_and_honours_retry_after(monkeypatch):
    monkeypatch.setattr(config, "PORTAL_LOGIN_ATTEMPTS", 3)
    monkeypatch.setattr(config, "PORTAL_LOGIN_BACKOFF_SECONDS", 2)
    monkeypatch.setattr(config, "PORTAL_LOGIN_MAX_WAIT_SECONDS", 10)
    portal = Portal()
    responses = iter([
        _LoginResponse(429, text="too many", headers={"Retry-After": "3"}),
        _LoginResponse(200, {"id": 1}),
    ])
    calls = []
    sleeps = []
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: calls.append(a) or next(responses))
    monkeypatch.setattr("portal.time.sleep", sleeps.append)
    try:
        assert portal.login() == {"id": 1}
    finally:
        portal.session.close()
    assert len(calls) == 2
    assert sleeps == [3.0]


def test_login_429_backoff_caps_and_reports_throttle(monkeypatch):
    monkeypatch.setattr(config, "PORTAL_LOGIN_ATTEMPTS", 3)
    monkeypatch.setattr(config, "PORTAL_LOGIN_BACKOFF_SECONDS", 2)
    monkeypatch.setattr(config, "PORTAL_LOGIN_MAX_WAIT_SECONDS", 5)
    portal = Portal()
    calls = []
    sleeps = []
    monkeypatch.setattr(
        portal, "_request",
        lambda *a, **k: calls.append(a) or _LoginResponse(429, text="too many"))
    monkeypatch.setattr("portal.time.sleep", sleeps.append)
    try:
        with pytest.raises(RuntimeError, match="throttled") as excinfo:
            portal.login()
    finally:
        portal.session.close()
    assert "429" in str(excinfo.value)
    assert len(calls) == 3
    assert sleeps == [2.0, 4.0]          # 8s capped? attempt 2 -> 4; attempt 3 not slept


def test_request_retries_429_for_safe_methods_with_backoff(monkeypatch):
    monkeypatch.setattr(config, "PORTAL_THROTTLE_BACKOFF_SECONDS", 1)
    monkeypatch.setattr(config, "PORTAL_THROTTLE_MAX_WAIT_SECONDS", 5)
    portal = Portal()
    calls = []
    sleeps = []
    monkeypatch.setattr(portal.session, "request",
                        lambda method, url, **kw: calls.append(method) or _Status(
                            429 if len(calls) < 3 else 200))
    monkeypatch.setattr("portal.time.sleep", sleeps.append)
    try:
        response = portal._request("GET", "rate-decks")
    finally:
        portal.session.close()
    assert response.status_code == 200
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]


def test_request_does_not_retry_429_on_unsafe_post(monkeypatch):
    portal = Portal()
    calls = []
    monkeypatch.setattr(portal.session, "request",
                        lambda method, url, **kw: calls.append(method) or _Status(429))
    try:
        response = portal._request("POST", "rate-decks", json={})
    finally:
        portal.session.close()
    assert response.status_code == 429
    assert len(calls) == 1


def test_request_gives_up_on_429_after_attempts(monkeypatch):
    monkeypatch.setattr(config, "PORTAL_THROTTLE_BACKOFF_SECONDS", 1)
    monkeypatch.setattr(config, "PORTAL_THROTTLE_MAX_WAIT_SECONDS", 5)
    portal = Portal()
    calls = []
    sleeps = []
    monkeypatch.setattr(portal.session, "request",
                        lambda method, url, **kw: calls.append(method) or _Status(429))
    monkeypatch.setattr("portal.time.sleep", sleeps.append)
    try:
        response = portal._request("GET", "rate-decks")
    finally:
        portal.session.close()
    assert response.status_code == 429
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]


def test_request_does_not_retry_a_client_error(monkeypatch):
    portal = Portal()
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(url)
        return _Status(404)

    monkeypatch.setattr(portal.session, "request", fake_request)
    try:
        assert portal._request("GET", "rate-decks/1").status_code == 404
    finally:
        portal.session.close()
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# trunk assignment                                                            #
# --------------------------------------------------------------------------- #
class _JsonResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status
        self.text = str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


TRUNK = {
    "id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK", "enabled": True,
    "rate_deck_id": 203, "inbound_rate_deck_id": None, "max_channels": 1200,
}


def test_get_trunk_unwraps_the_trunk_object(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: _JsonResponse({"owner": {"id": 59}, "trunk": TRUNK}))
    try:
        assert portal.get_trunk(87)["id"] == 87
    finally:
        portal.session.close()


def test_assign_rate_deck_sends_only_the_changed_field(monkeypatch):
    portal = Portal()
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return _JsonResponse({"id": 87, "rate_deck_id": 412})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        result = portal.assign_rate_deck(87, 412)
    finally:
        portal.session.close()

    method, path, kwargs = calls[0]
    assert len(calls) == 1                       # no GET, no full-body PATCH
    assert (method, path) == ("PATCH", "carrier-trunks/87")
    assert kwargs["json"] == {"rate_deck_id": 412}
    assert result["rate_deck_id"] == 412


def test_assign_inbound_uses_the_inbound_field(monkeypatch):
    portal = Portal()
    sent = {}

    def fake_request(method, path, **kwargs):
        sent.update(kwargs["json"])
        return _JsonResponse({})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        portal.assign_rate_deck(87, 412, inbound=True)
    finally:
        portal.session.close()

    assert sent == {"inbound_rate_deck_id": 412}


def test_assign_failure_raises(monkeypatch):
    portal = Portal()

    def fake_request(method, path, **kwargs):
        return _JsonResponse({"detail": "nope"}, status=400)

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        with pytest.raises(RuntimeError, match="assign deck 412"):
            portal.assign_rate_deck(87, 412)
    finally:
        portal.session.close()


# --------------------------------------------------------------------------- #
# HTTP & upload hardening                                                     #
# --------------------------------------------------------------------------- #

def test_paginate_raises_on_http_error(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request", lambda *a, **k: _JsonResponse({"detail": "nope"}, status=401))
    try:
        with pytest.raises(RuntimeError, match="401"):
            portal.list_decks()
    finally:
        portal.session.close()


def test_upload_network_error_returns_failure_dict(monkeypatch, tmp_path):
    import requests

    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")
    portal = Portal()
    monkeypatch.setattr(
        portal.session,
        "post",
        lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("reset")),
    )
    try:
        result = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()

    assert result["ok"] is False
    assert "reset" in result["error"]


def test_upload_handles_null_errors_and_bad_poll_status(monkeypatch, tmp_path):
    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")
    portal = Portal()
    monkeypatch.setattr(portal.session, "post", lambda *a, **k: _JsonResponse({"id": "job1"}, status=202))
    monkeypatch.setattr(
        portal,
        "_request",
        lambda *a, **k: _JsonResponse({"state": "done", "result": {"imported": 5, "errors": None}}),
    )
    try:
        result = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()

    assert result["ok"] is True
    assert result["imported"] == 5

    portal2 = Portal()
    monkeypatch.setattr(portal2.session, "post", lambda *a, **k: _JsonResponse({"id": "job2"}, status=202))
    monkeypatch.setattr(portal2, "_request", lambda *a, **k: _JsonResponse({"detail": "err"}, status=500))
    try:
        failed = portal2.upload_rate_deck(199, csv_file)
    finally:
        portal2.session.close()

    assert failed["ok"] is False
    assert "500" in failed["error"]


# --------------------------------------------------------------------------- #
# safe retry, re-auth, and truncation guards                                  #
# --------------------------------------------------------------------------- #

def test_post_is_not_retried_by_default(monkeypatch):
    """A create/import POST may already have committed; a blind retry could duplicate it."""
    portal = Portal()
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(method)
        return _Status(503)

    monkeypatch.setattr(portal.session, "request", fake_request)
    monkeypatch.setattr("portal.time.sleep", lambda *_: None)
    try:
        response = portal._request("POST", "rate-decks")
    finally:
        portal.session.close()

    assert response.status_code == 503
    assert calls == ["POST"]


def test_create_recovers_a_deck_created_before_a_transient_error(monkeypatch):
    """If the POST failed after the switch committed, reuse the deck found by name."""
    import requests

    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("reset")))
    monkeypatch.setattr(portal, "find_deck_id", lambda name: 42)
    try:
        result = portal.create_rate_deck("BTCL TNT 11/14/2026")
    finally:
        portal.session.close()

    assert result["id"] == 42
    assert result["recovered"] is True


def test_request_reauthenticates_once_on_401(monkeypatch):
    portal = Portal()
    calls, logins = [], []

    def fake_request(method, url, **kwargs):
        calls.append(method)
        return _Status(401 if len(calls) == 1 else 200)

    monkeypatch.setattr(portal.session, "request", fake_request)
    monkeypatch.setattr(portal, "login", lambda: logins.append(True) or {})
    try:
        response = portal._request("GET", "rate-decks")
    finally:
        portal.session.close()

    assert response.status_code == 200
    assert len(calls) == 2
    assert logins == [True]


def test_paginate_refuses_to_truncate_at_the_guard(monkeypatch):
    portal = Portal()

    def fake_request(method, path, **kwargs):
        return _Response({"rate-decks": [{"id": i} for i in range(Portal.PAGE_SIZE)]})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        with pytest.raises(RuntimeError, match="50,000"):
            portal._paginate("rate-decks", "rate-decks")
    finally:
        portal.session.close()


def test_upload_post_is_attempted_once(monkeypatch, tmp_path):
    """The import is insert-only; retrying the multipart POST could import twice."""
    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")
    portal = Portal()
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(True)
        return _JsonResponse({"detail": "unavailable"}, status=503)

    monkeypatch.setattr(portal.session, "post", fake_post)
    try:
        result = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()

    assert result["ok"] is False
    assert len(calls) == 1


def test_upload_reauthenticates_once_on_401(monkeypatch, tmp_path):
    """An expired cookie means the import was not accepted, so replaying it is safe."""
    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")
    portal = Portal()
    calls, logins = [], []
    responses = iter([
        _JsonResponse({"detail": "expired"}, status=401),
        _JsonResponse({"id": "job1"}, status=202),
    ])

    def fake_post(*args, **kwargs):
        calls.append(True)
        return next(responses)

    monkeypatch.setattr(portal.session, "post", fake_post)
    monkeypatch.setattr(portal, "login", lambda: logins.append(True) or {})
    monkeypatch.setattr(
        portal, "_request",
        lambda *a, **k: _JsonResponse({"state": "done",
                                       "result": {"imported": 1, "errors": 0}}),
    )
    try:
        result = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()

    assert result["ok"] is True
    assert len(calls) == 2
    assert logins == [True]


def test_get_deck_rows_paginates_and_keeps_only_rate_fields(monkeypatch):
    """A whole deck is six figures of rows; the diff needs only the four rate fields."""
    size = Portal.PAGE_SIZE
    pages = {
        0: [{"id": i, "prefix": f"120{i:04d}", "inter_rate": "0.001",
             "intra_rate": "0.002", "indeterminate_rate": "0.002", "enabled": True}
            for i in range(size)],
        size: [{"id": 9, "prefix": "1201200", "inter_rate": "0.0012",
                "intra_rate": "0.0012", "indeterminate_rate": "0.0012",
                "connect_fee": "0", "init_duration": 12, "increment": 6,
                "grace_time": 0}],
    }
    calls = []
    portal = Portal()

    def fake_request(method, path, **kwargs):
        offset = kwargs["params"]["offset"]
        calls.append((path, offset))
        return _Response({"rates": pages.get(offset, []), "money": True})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        rows = portal.get_deck_rows(203)
    finally:
        portal.session.close()

    assert len(rows) == size + 1
    assert calls[0][0] == "rate-decks/203/rates"
    assert [offset for _, offset in calls] == [0, size]
    assert rows[-1] == {"prefix": "1201200", "inter_rate": "0.0012",
                        "intra_rate": "0.0012", "indeterminate_rate": "0.0012",
                        "connect_fee": "0", "init_duration": 12, "increment": 6,
                        "grace_time": 0}
    assert "id" not in rows[-1]              # extra portal fields are dropped


def test_get_deck_rows_reports_progress_and_paces_requests(monkeypatch):
    portal = Portal()
    seen = []
    captured = {}

    def fake_paginate(path, key, params=None, **kwargs):
        captured.update(kwargs)
        for count in (Portal.PAGE_SIZE, Portal.PAGE_SIZE + 1):
            kwargs["on_progress"](count)
        return []

    monkeypatch.setattr(portal, "_paginate", fake_paginate)
    try:
        monkeypatch.setattr(config, "RATES_MIN_INTERVAL_SECONDS", 0.25)
        portal.get_deck_rows(203, on_progress=seen.append)
    finally:
        portal.session.close()

    assert seen == [Portal.PAGE_SIZE, Portal.PAGE_SIZE + 1]
    assert captured["min_interval"] == 0.25


class _ExportResponse:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = content
        self.text = content.decode("utf-8", errors="replace") if content else str(self._body)

    def json(self):
        return self._body


def test_get_deck_rows_prefers_export_job(monkeypatch):
    monkeypatch.setattr(config, "RATES_EXPORT_ENABLED", True)
    monkeypatch.setattr(config, "RATES_EXPORT_POLL_SECONDS", 0)
    csv_bytes = (
        "Prefix,Destination,\"Inter Rate\",\"Intra Rate\",\"Indeterminate Rate\","
        "\"Connect Fee\",\"Init Duration\",Increment,\"Grace Time\"\n"
        "1204,NANPA,0.022000,0.022000,0.022000,0.000000,12,6,0\n"
        "1201200,NANPA,0.001200,0.001300,0.001300,0,12,6,0\n"
    ).encode("utf-8")
    calls = []
    portal = Portal()

    def fake_request(method, path, **kwargs):
        calls.append((method, path))
        if method == "POST" and path == "rate-decks/250/rates/export":
            return _ExportResponse(202, {"id": "jobxyz", "state": "queued"})
        if method == "GET" and path == "jobs/jobxyz":
            return _ExportResponse(200, {"id": "jobxyz", "state": "done",
                                         "result": {"file": "x.csv", "rows": 2}})
        if method == "GET" and path == "jobs/jobxyz/file":
            return _ExportResponse(200, content=csv_bytes)
        raise AssertionError(f"unexpected portal call {method} {path}")

    monkeypatch.setattr(portal, "_request", fake_request)
    seen = []
    try:
        rows = portal.get_deck_rows(250, on_progress=seen.append)
    finally:
        portal.session.close()

    assert calls == [
        ("POST", "rate-decks/250/rates/export"),
        ("GET", "jobs/jobxyz"),
        ("GET", "jobs/jobxyz/file"),
    ]
    assert rows == [
        {"prefix": "1204", "inter_rate": "0.022000", "intra_rate": "0.022000",
         "indeterminate_rate": "0.022000", "connect_fee": "0.000000",
         "init_duration": "12", "increment": "6", "grace_time": "0"},
        {"prefix": "1201200", "inter_rate": "0.001200", "intra_rate": "0.001300",
         "indeterminate_rate": "0.001300", "connect_fee": "0",
         "init_duration": "12", "increment": "6", "grace_time": "0"},
    ]
    assert seen[-1] == 2


def test_get_deck_rows_falls_back_to_pagination_when_export_fails(monkeypatch):
    monkeypatch.setattr(config, "RATES_EXPORT_ENABLED", True)
    size = Portal.PAGE_SIZE
    pages = {
        0: [{"prefix": f"120{i:04d}", "inter_rate": "0.001", "intra_rate": "0.002",
             "indeterminate_rate": "0.002", "connect_fee": "0", "init_duration": 12,
             "increment": 6, "grace_time": 0} for i in range(size)],
        size: [{"prefix": "1201200", "inter_rate": "0.0012", "intra_rate": "0.0012",
                "indeterminate_rate": "0.0012", "connect_fee": "0",
                "init_duration": 12, "increment": 6, "grace_time": 0}],
    }
    calls = []
    portal = Portal()

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs.get("params")))
        if path.endswith("/rates/export"):
            return _ExportResponse(404, {"detail": "not found"})
        offset = kwargs["params"]["offset"]
        return _Response({"rates": pages.get(offset, []), "money": True})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        rows = portal.get_deck_rows(203)
    finally:
        portal.session.close()

    assert calls[0][1].endswith("/rates/export")
    assert len(rows) == size + 1
    assert any(path == "rate-decks/203/rates" for _, path, _ in calls)


def test_get_deck_rows_records_why_export_fell_back_to_pagination(monkeypatch):
    monkeypatch.setattr(config, "RATES_EXPORT_ENABLED", True)
    recorded = []
    monkeypatch.setattr(
        timing, "record", lambda name, ms, **kw: recorded.append((name, kw)))
    portal = Portal()

    def fake_request(method, path, **kwargs):
        if path.endswith("/rates/export"):
            return _ExportResponse(404, {"detail": "not found"})
        return _Response({"rates": [], "money": True})

    monkeypatch.setattr(portal, "_request", fake_request)
    try:
        rows = portal.get_deck_rows(203)
    finally:
        portal.session.close()

    assert rows == []
    fallbacks = [kw for name, kw in recorded if name == "export_deck_rows_fallback"]
    assert len(fallbacks) == 1
    assert fallbacks[0]["deck_id"] == 203
    assert fallbacks[0]["scope"] == "portal"
    assert "404" in fallbacks[0]["error"]


def test_get_deck_rows_uses_the_raised_diff_cap(monkeypatch):
    """A deck may exceed the 50k guard that protects list endpoints, but not DIFF_MAX_ROWS."""
    monkeypatch.setattr(config, "DIFF_MAX_ROWS", 5)
    portal = Portal()
    page = [{"prefix": str(i)} for i in range(Portal.PAGE_SIZE)]
    monkeypatch.setattr(portal, "_request", lambda *a, **k: _Response({"rates": page}))
    try:
        with pytest.raises(RuntimeError, match="5"):
            portal.get_deck_rows(203)
    finally:
        portal.session.close()


def test_get_trunk_active_deck_id_reads_rate_deck_id(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "get_trunk", lambda tid: {"id": tid, "rate_deck_id": 203})
    try:
        assert portal.get_trunk_active_deck_id(87) == 203
    finally:
        portal.session.close()


def test_upload_reports_an_errors_file(monkeypatch, tmp_path):
    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")
    portal = Portal()
    monkeypatch.setattr(portal.session, "post",
                        lambda *a, **k: _JsonResponse({"id": "job1"}, status=202))
    monkeypatch.setattr(
        portal, "_request",
        lambda *a, **k: _JsonResponse({
            "state": "done",
            "result": {"imported": 1, "errors": 1},
            "has_errors_file": True,
        }),
    )
    try:
        result = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()

    assert result["ok"] is False
    assert result["has_errors_file"] is True


# --------------------------------------------------------------------------- #
# response contract validation                                                #
# --------------------------------------------------------------------------- #

def test_list_decks_missing_wrapper_raises_contract_error(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: _JsonResponse({"unexpected": []}))
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.list_decks()
    finally:
        portal.session.close()

    error = excinfo.value
    assert error.kind == "schema"
    assert error.method == "GET" and error.path == "rate-decks"


def test_http_404_is_classified_as_endpoint_moved(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(
        portal, "_request",
        lambda *a, **k: _JsonResponse({"detail": "not found"}, status=404))
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.list_trunks()
    finally:
        portal.session.close()

    error = excinfo.value
    assert error.kind == "endpoint_moved"
    assert error.status == 404
    assert error.path == "carrier-trunks"


def test_get_trunk_missing_rate_deck_id_is_a_schema_violation(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: _JsonResponse({"id": 87, "name": "Trunk"}))
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.get_trunk(87)
    finally:
        portal.session.close()

    assert excinfo.value.kind == "schema"
    assert "rate_deck_id" in str(excinfo.value)


def test_create_deck_requires_id_and_name(monkeypatch):
    for body, expected in (({"name": "deck", "reload_pushed": True}, "id"),
                           ({"id": 5, "reload_pushed": True}, "name")):
        portal = Portal()

        def fake_request(*args, _body=body, **kwargs):
            return _JsonResponse(_body, status=201)

        monkeypatch.setattr(portal, "_request", fake_request)
        try:
            with pytest.raises(PortalContractError) as excinfo:
                portal.create_rate_deck("deck")
        finally:
            portal.session.close()
        assert excinfo.value.kind == "schema"
        assert expected in str(excinfo.value)


def test_get_deck_requires_enabled_and_rate_count(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: _JsonResponse({"id": 199, "name": "deck",
                                                       "rate_count": 5}))
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.get_deck(199)
    finally:
        portal.session.close()

    assert excinfo.value.kind == "schema"
    assert "enabled" in str(excinfo.value)


def test_probe_rates_validates_rates_shape(monkeypatch):
    portal = Portal()
    monkeypatch.setattr(portal, "_request",
                        lambda *a, **k: _JsonResponse({"rates": [{"prefix": "1"}]}))
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.probe_rates(199)
    finally:
        portal.session.close()

    assert excinfo.value.kind == "schema"
    assert excinfo.value.path == "rate-decks/199/rates"


def test_login_html_page_is_classified_as_login_html(monkeypatch):
    portal = Portal()
    html = _LoginResponse(200, text="<html><body>Sign in</body></html>",
                          headers={"content-type": "text/html"})
    monkeypatch.setattr(portal, "_request", lambda *a, **k: html)
    try:
        with pytest.raises(PortalContractError) as excinfo:
            portal.login()
    finally:
        portal.session.close()

    assert excinfo.value.kind == "login_html"


def test_upload_schema_violations_return_typed_failures(monkeypatch, tmp_path):
    csv_file = tmp_path / "rates.csv"
    csv_file.write_text("prefix\n1201200\n", encoding="utf-8")

    portal = Portal()
    monkeypatch.setattr(portal.session, "post",
                        lambda *a, **k: _JsonResponse({"id": "job1"}, status=202))
    monkeypatch.setattr(
        portal, "_request",
        lambda *a, **k: _JsonResponse({"result": {"imported": 1, "errors": 0}}))
    try:
        missing_state = portal.upload_rate_deck(199, csv_file)
    finally:
        portal.session.close()
    assert missing_state["ok"] is False
    assert missing_state["kind"] == "schema"
    assert "state" in missing_state["error"]

    portal2 = Portal()
    monkeypatch.setattr(portal2.session, "post",
                        lambda *a, **k: _JsonResponse({"id": "job2"}, status=202))
    monkeypatch.setattr(
        portal2, "_request",
        lambda *a, **k: _JsonResponse({"state": "done",
                                       "result": {"imported": 1}}))
    try:
        missing_errors = portal2.upload_rate_deck(199, csv_file)
    finally:
        portal2.session.close()
    assert missing_errors["ok"] is False
    assert missing_errors["kind"] == "schema"
    assert "errors" in missing_errors["error"]

