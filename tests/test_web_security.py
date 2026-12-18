"""Auth primitives for the dashboard: scrypt hashes, throttle and CSRF helpers."""
import io
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import dumm_e
from webapp import security
from webapp.app import create_app
from webapp.routes.auth import _client_ip


def test_password_hash_roundtrip_and_rejection():
    stored = security.hash_password("s3cret")

    assert stored.startswith("scrypt$")
    assert len(stored.split("$")) == 3
    assert security.verify_password("s3cret", stored) is True
    assert security.verify_password("wrong", stored) is False
    assert security.verify_password("s3cret", "not-a-hash") is False
    assert security.verify_password("s3cret", "md5$aa$bb") is False


def test_two_hashes_differ_because_of_the_salt():
    assert security.hash_password("same") != security.hash_password("same")


def test_check_credentials_uses_the_configured_operator(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", security.hash_password("s3cret"))

    assert security.check_credentials("admin", "s3cret") is True
    assert security.check_credentials("admin", "nope") is False
    assert security.check_credentials("other", "s3cret") is False


def test_check_credentials_is_false_when_not_configured(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", "")

    assert security.check_credentials("", "") is False


def test_login_throttle_blocks_after_five_failures_then_expires():
    now = [100.0]
    throttle = security.LoginThrottle(clock=lambda: now[0])

    for _ in range(5):
        throttle.record_failure("1.2.3.4")
    assert throttle.is_blocked("1.2.3.4") is True
    assert throttle.is_blocked("9.9.9.9") is False

    now[0] += 15 * 60 + 1
    assert throttle.is_blocked("1.2.3.4") is False


def test_login_throttle_reset_clears_failures():
    throttle = security.LoginThrottle(clock=lambda: 10.0)
    for _ in range(5):
        throttle.record_failure("1.2.3.4")

    throttle.reset("1.2.3.4")

    assert throttle.is_blocked("1.2.3.4") is False


def test_csrf_helper_is_constant_time_and_rejects_missing():
    token = security.new_csrf_token()
    assert security.valid_csrf(token, token) is True
    assert security.valid_csrf(token, token + "x") is False
    assert security.valid_csrf(token, None) is False
    assert security.valid_csrf(None, token) is False


def test_hash_password_cli_prints_a_usable_hash(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("pa55word\n"))

    assert dumm_e.main(["--hash-password"]) == 0

    line = capsys.readouterr().out.strip()
    assert line.startswith("WEB_PASSWORD_HASH=scrypt$")
    assert security.verify_password("pa55word", line.split("=", 1)[1]) is True


# --- reverse-proxy client identity and fail-closed session secret -----------

class _FakeRequest:
    def __init__(self, headers, host="testclient"):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.client = type("Client", (), {"host": host})()


def test_client_ip_prefers_real_ip_over_spoofable_forwarded_for():
    request = _FakeRequest({
        "X-Real-IP": "203.0.113.9",
        "X-Forwarded-For": "1.2.3.4, 203.0.113.9",
    })

    assert _client_ip(request) == "203.0.113.9"


def test_client_ip_uses_the_rightmost_forwarded_entry_not_the_client_supplied_one():
    request = _FakeRequest({"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})

    assert _client_ip(request) == "203.0.113.9"


def test_client_ip_falls_back_to_the_socket_peer_for_missing_or_garbage_headers():
    assert _client_ip(_FakeRequest({})) == "testclient"
    assert _client_ip(_FakeRequest({"X-Forwarded-For": "not-an-ip, 203.0.113.9"})) == "203.0.113.9"
    assert _client_ip(_FakeRequest({"X-Real-IP": "boom",
                                    "X-Forwarded-For": "garbage"})) == "testclient"


def test_create_app_refuses_to_start_without_a_session_secret(monkeypatch):
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "")

    with pytest.raises(RuntimeError, match="WEB_SECRET_KEY"):
        create_app()


def test_create_app_refuses_a_whitespace_only_session_secret(monkeypatch):
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "   ")

    with pytest.raises(RuntimeError, match="WEB_SECRET_KEY"):
        create_app()
