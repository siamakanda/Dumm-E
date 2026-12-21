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
PASSWORD_SETTING_KEY = "web_password_hash"
PASSWORD_EPOCH_KEY = "web_password_epoch"
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256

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


def _setting(active, key: str) -> str | None:
    row = active.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _write_setting(active, key: str, value: str) -> None:
    active.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _epoch_number(value) -> int:
    try:
        return max(0, int(str(value or "0").strip()))
    except (TypeError, ValueError):
        return 0


def active_password_hash(*, conn=None) -> str:
    """The dashboard password hash currently in force.

    A password changed from Settings is stored in the SQLite ``settings`` table so the app
    never rewrites ``.env``. The ``.env`` hash is the fallback only when the lookup succeeded
    and no override row exists; a database error fails closed instead of reviving the old
    ``.env`` password.
    """
    active = conn
    owned = False
    try:
        if active is None:
            import db as _db
            active = _db.connect()
            owned = True
    except Exception:  # noqa: BLE001 - cannot reach the store: deny login
        return ""
    try:
        try:
            value = _setting(active, PASSWORD_SETTING_KEY)
        except Exception:  # noqa: BLE001 - DB/schema error: do not fall back
            return ""
        if value and value.strip():
            return value
        return str(config.WEB_PASSWORD_HASH or "")
    finally:
        if owned and active is not None:
            active.close()


def password_epoch(*, conn=None) -> str:
    """Current password-change generation used to invalidate older sessions."""
    active = conn
    owned = False
    try:
        if active is None:
            import db as _db
            active = _db.connect()
            owned = True
    except Exception:  # noqa: BLE001 - fail closed to epoch zero
        return "0"
    try:
        try:
            return str(_epoch_number(_setting(active, PASSWORD_EPOCH_KEY)))
        except Exception:  # noqa: BLE001
            return "0"
    finally:
        if owned and active is not None:
            active.close()


def save_password_hash(password_hash: str, *, conn=None) -> str:
    """Persist a new password hash and bump the session epoch atomically.

    Returns the new epoch string so the caller can keep its own session signed in while all
    other sessions are invalidated. Never edits ``.env``.
    """
    value = str(password_hash or "").strip()
    if not value.startswith("scrypt$"):
        raise ValueError("invalid password hash")
    active = conn
    owned = False
    if active is None:
        import db as _db
        active = _db.connect()
        owned = True
    try:
        with active:
            current = _epoch_number(_setting(active, PASSWORD_EPOCH_KEY))
            new_epoch = str(current + 1)
            _write_setting(active, PASSWORD_SETTING_KEY, value)
            _write_setting(active, PASSWORD_EPOCH_KEY, new_epoch)
        return new_epoch
    finally:
        if owned:
            active.close()


def validate_new_password(password: str, confirm: str, *, current_hash: str = "") -> str | None:
    """Return a human validation error for a new password, or ``None`` when acceptable."""
    if not str(password or "").strip():
        return "Enter a new password."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"New password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"New password must be at most {MAX_PASSWORD_LENGTH} characters."
    if password != confirm:
        return "New passwords do not match."
    if current_hash and verify_password(password, current_hash):
        return "New password must be different from the current password."
    return None


def check_credentials(username: str, password: str) -> bool:
    """Constant-time check against the single configured operator."""
    stored = active_password_hash()
    if not config.WEB_USERNAME or not stored:
        return False
    user_ok = hmac.compare_digest(str(username or ""), str(config.WEB_USERNAME))
    password_ok = verify_password(password, stored)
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
password_throttle = LoginThrottle()
