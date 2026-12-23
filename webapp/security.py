"""Dashboard auth, users/roles, CSRF and security headers (DASHBOARD_PLAN §4)."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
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
ROLES = ("admin", "operator")
ROLE_LABELS = {"admin": "Admin", "operator": "Operator"}
WRITE_ROLES = frozenset(ROLES)
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$")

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


def _db_conn(conn=None):
    if conn is not None:
        return conn, False
    import db as _db
    return _db.connect(), True


def _public_user(row) -> dict:
    return {
        "id": int(row["id"]), "username": str(row["username"]),
        "display_name": str(row["display_name"] or ""), "role": str(row["role"]),
        "active": bool(row["active"]), "session_epoch": int(row["session_epoch"] or 1),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "last_login_at": row["last_login_at"],
        "password_changed_at": row["password_changed_at"],
    }


def ensure_legacy_user(*, conn=None) -> dict | None:
    """Seed the original ``.env`` operator as an admin when the users table is empty."""
    active, owned = _db_conn(conn)
    try:
        count = int(active.execute("SELECT COUNT(*) FROM users").fetchone()[0] or 0)
        if count:
            return None
        username = str(config.WEB_USERNAME or "").strip()
        stored = active_password_hash(conn=active)
        if not username or not stored or not stored.startswith("scrypt$"):
            return None
        import db as _db
        stamp = _db.now_utc()
        with active:
            active.execute(
                "INSERT OR IGNORE INTO users"
                " (username, display_name, password_hash, role, active, session_epoch,"
                "  created_at, updated_at)"
                " VALUES (?, ?, ?, 'admin', 1, 1, ?, ?)",
                (username, "Administrator", stored, stamp, stamp))
        row = active.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return _public_user(row) if row else None
    except Exception:  # noqa: BLE001 - auth fails closed when the store is unavailable
        return None
    finally:
        if owned:
            active.close()


def list_users(*, conn=None) -> list[dict]:
    active, owned = _db_conn(conn)
    try:
        rows = active.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [_public_user(row) for row in rows]
    except Exception:  # noqa: BLE001
        return []
    finally:
        if owned and active is not None:
            active.close()


def get_user(user_id, *, conn=None) -> dict | None:
    try:
        target = int(user_id)
    except (TypeError, ValueError):
        return None
    active, owned = _db_conn(conn)
    try:
        row = active.execute("SELECT * FROM users WHERE id=?", (target,)).fetchone()
        return _public_user(row) if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owned and active is not None:
            active.close()


def get_user_by_username(username: str, *, conn=None) -> dict | None:
    active, owned = _db_conn(conn)
    try:
        row = active.execute("SELECT * FROM users WHERE username=?",
                             (str(username or "").strip(),)).fetchone()
        return _public_user(row) if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owned and active is not None:
            active.close()


def _raw_user(user_id, active) -> sqlite3.Row | None:
    return active.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()


def user_password_hash(user_id, *, conn=None) -> str:
    active, owned = _db_conn(conn)
    try:
        row = _raw_user(user_id, active)
        return str(row["password_hash"]) if row else ""
    except Exception:  # noqa: BLE001
        return ""
    finally:
        if owned and active is not None:
            active.close()


def authenticate_user(username: str, password: str, *, conn=None) -> dict | None:
    """Verify credentials against active dashboard users; updates last_login_at."""
    active, owned = _db_conn(conn)
    try:
        ensure_legacy_user(conn=active)
        row = active.execute("SELECT * FROM users WHERE username=?",
                             (str(username or "").strip(),)).fetchone()
        if row is None or not bool(row["active"]):
            return None
        if not verify_password(password, str(row["password_hash"] or "")):
            return None
        import db as _db
        stamp = _db.now_utc()
        with active:
            active.execute("UPDATE users SET last_login_at=?, updated_at=? WHERE id=?",
                           (stamp, stamp, int(row["id"])))
        refreshed = _raw_user(row["id"], active)
        return _public_user(refreshed)
    except Exception:  # noqa: BLE001 - fail closed
        return None
    finally:
        if owned and active is not None:
            active.close()


def verify_user_session(user_id, session_epoch, *, conn=None) -> dict | None:
    """Return the active user only when the session epoch still matches."""
    active, owned = _db_conn(conn)
    try:
        row = _raw_user(user_id, active)
        if row is None or not bool(row["active"]):
            return None
        if str(int(row["session_epoch"] or 1)) != str(session_epoch or ""):
            return None
        return _public_user(row)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if owned and active is not None:
            active.close()


def normalize_username(raw) -> str:
    text = str(raw or "").strip()
    if not _USERNAME_RE.match(text):
        raise ValueError(
            "Username must be 3–32 characters: letters, digits, dot, dash or underscore.")
    return text


def normalize_display_name(raw) -> str:
    text = " ".join(str(raw or "").replace("\r", " ").replace("\n", " ").split())
    if len(text) > 80:
        raise ValueError("Display name must be at most 80 characters.")
    return text


def normalize_role(raw) -> str:
    role = str(raw or "").strip().lower()
    if role not in ROLES:
        raise ValueError("Role must be admin or operator.")
    return role


def _active_admin_count(active, *, excluding: int | None = None) -> int:
    if excluding is None:
        row = active.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()
    else:
        row = active.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1 AND id<>?",
            (int(excluding),)).fetchone()
    return int(row[0] or 0)


def create_user(username: str, password: str, *, role: str = "operator",
                display_name: str = "", active: bool = True, conn=None) -> dict:
    user_name = normalize_username(username)
    display = normalize_display_name(display_name)
    role_value = normalize_role(role)
    problem = validate_new_password(password, password)
    if problem:
        raise ValueError(problem.replace("New password", "Password"))
    import db as _db
    stamp = _db.now_utc()
    active_conn, owned = _db_conn(conn)
    try:
        with active_conn:
            try:
                cur = active_conn.execute(
                    "INSERT INTO users"
                    " (username, display_name, password_hash, role, active, session_epoch,"
                    "  created_at, updated_at, password_changed_at)"
                    " VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (user_name, display or None, hash_password(password), role_value,
                     1 if active else 0, stamp, stamp, stamp))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Username '{user_name}' already exists.") from exc
            row = _raw_user(cur.lastrowid, active_conn)
            return _public_user(row)
    finally:
        if owned and active_conn is not None:
            active_conn.close()


def update_user(user_id: int, *, username: str | None = None,
                display_name: str | None = None, role: str | None = None,
                active: bool | None = None, conn=None) -> dict:
    import db as _db
    stamp = _db.now_utc()
    active_conn, owned = _db_conn(conn)
    try:
        with active_conn:
            row = _raw_user(user_id, active_conn)
            if row is None:
                raise LookupError(f"user {user_id} not found")
            new_username = (row["username"] if username is None
                            else normalize_username(username))
            new_display = (str(row["display_name"] or "") if display_name is None
                           else normalize_display_name(display_name))
            new_role = (str(row["role"]) if role is None else normalize_role(role))
            new_active = bool(row["active"]) if active is None else bool(active)
            was_active_admin = bool(row["active"]) and str(row["role"]) == "admin"
            stays_active_admin = new_active and new_role == "admin"
            if was_active_admin and not stays_active_admin:
                if _active_admin_count(active_conn, excluding=user_id) == 0:
                    raise ValueError("At least one active admin account is required.")
            epoch_bump = 1 if new_username != str(row["username"]) else 0
            try:
                active_conn.execute(
                    "UPDATE users SET username=?, display_name=?, role=?, active=?,"
                    " session_epoch=session_epoch+?, updated_at=? WHERE id=?",
                    (new_username, new_display or None, new_role, 1 if new_active else 0,
                     epoch_bump, stamp, int(user_id)))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Username '{new_username}' already exists.") from exc
            return _public_user(_raw_user(user_id, active_conn))
    finally:
        if owned and active_conn is not None:
            active_conn.close()


def toggle_user(user_id: int, *, current_user_id: int | None = None, conn=None) -> dict:
    active_conn, owned = _db_conn(conn)
    try:
        with active_conn:
            row = _raw_user(user_id, active_conn)
            if row is None:
                raise LookupError(f"user {user_id} not found")
            if bool(row["active"]) and current_user_id is not None \
                    and int(user_id) == int(current_user_id):
                raise ValueError("You cannot disable the signed-in account.")
            new_active = 0 if bool(row["active"]) else 1
            if (bool(row["active"]) and str(row["role"]) == "admin"
                    and _active_admin_count(active_conn, excluding=user_id) == 0):
                raise ValueError("At least one active admin account is required.")
            import db as _db
            stamp = _db.now_utc()
            active_conn.execute(
                "UPDATE users SET active=?, updated_at=? WHERE id=?",
                (new_active, stamp, int(user_id)))
            return _public_user(_raw_user(user_id, active_conn))
    finally:
        if owned and active_conn is not None:
            active_conn.close()


def delete_user(user_id: int, *, current_user_id: int | None = None,
                conn=None) -> dict:
    active_conn, owned = _db_conn(conn)
    try:
        with active_conn:
            row = _raw_user(user_id, active_conn)
            if row is None:
                raise LookupError(f"user {user_id} not found")
            if current_user_id is not None and int(user_id) == int(current_user_id):
                raise ValueError("You cannot delete the signed-in account.")
            if (bool(row["active"]) and str(row["role"]) == "admin"
                    and _active_admin_count(active_conn, excluding=user_id) == 0):
                raise ValueError("At least one active admin account is required.")
            active_conn.execute("DELETE FROM users WHERE id=?", (int(user_id),))
            return _public_user(row)
    finally:
        if owned and active_conn is not None:
            active_conn.close()


def update_user_password(user_id: int, password_hash: str, *, conn=None) -> dict:
    value = str(password_hash or "").strip()
    if not value.startswith("scrypt$"):
        raise ValueError("invalid password hash")
    import db as _db
    stamp = _db.now_utc()
    active_conn, owned = _db_conn(conn)
    try:
        with active_conn:
            row = _raw_user(user_id, active_conn)
            if row is None:
                raise LookupError(f"user {user_id} not found")
            active_conn.execute(
                "UPDATE users SET password_hash=?, session_epoch=session_epoch+1,"
                " password_changed_at=?, updated_at=? WHERE id=?",
                (value, stamp, stamp, int(user_id)))
            return _public_user(_raw_user(user_id, active_conn))
    finally:
        if owned and active_conn is not None:
            active_conn.close()


def reset_user_password(user_id: int, new_password: str, confirm_password: str,
                        *, conn=None) -> dict:
    current = user_password_hash(user_id, conn=conn)
    if not current:
        raise LookupError(f"user {user_id} not found")
    problem = validate_new_password(new_password, confirm_password, current_hash=current)
    if problem:
        raise ValueError(problem)
    return update_user_password(user_id, hash_password(new_password), conn=conn)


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
