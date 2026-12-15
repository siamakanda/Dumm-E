"""Single-operator auth, CSRF and security headers for the dashboard (DASHBOARD_PLAN §4)."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

import config

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
DKLEN = 64
SALT_BYTES = 16

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def hash_password(password: str) -> str:
    """Return ``scrypt$<salt_hex>$<hash_hex>`` with a fresh random salt."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        str(password).encode("utf-8"), salt=salt,
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=DKLEN)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = str(stored).split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    if not expected:
        return False
    actual = hashlib.scrypt(
        str(password).encode("utf-8"), salt=salt,
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=len(expected))
    return hmac.compare_digest(actual, expected)


def check_credentials(username: str, password: str) -> bool:
    """Constant-time check against the single configured operator."""
    if not config.WEB_USERNAME or not config.WEB_PASSWORD_HASH:
        return False
    user_ok = hmac.compare_digest(str(username or ""), str(config.WEB_USERNAME))
    password_ok = verify_password(password, config.WEB_PASSWORD_HASH)
    return user_ok and password_ok


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def valid_csrf(expected: str | None, provided: str | None) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(expected), str(provided))


class LoginThrottle:
    """Max ``max_attempts`` failed logins per IP per sliding window (in-memory)."""

    def __init__(self, *, max_attempts: int = 5, window_seconds: int = 15 * 60,
                 clock=None):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._clock = clock
        self._failures: dict[str, list[float]] = {}

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _recent(self, ip: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [stamp for stamp in self._failures.get(ip, []) if stamp > cutoff]
        if recent:
            self._failures[ip] = recent
        else:
            self._failures.pop(ip, None)
        return recent

    def is_blocked(self, ip: str) -> bool:
        return len(self._recent(ip, self._now())) >= self.max_attempts

    def record_failure(self, ip: str) -> None:
        now = self._now()
        recent = self._recent(ip, now)
        recent.append(now)
        self._failures[ip] = recent

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)


login_throttle = LoginThrottle()
