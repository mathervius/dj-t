"""Small username/password accounts and persistent login sessions.

This is intentionally a family/shop LAN feature, not an enterprise identity
system: no email, OAuth, invitations, or public registration. Passwords are
stored as scrypt hashes and browser cookies contain only random bearer tokens
whose hashes are stored server-side.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3

from .db import now_iso

COOKIE_NAME = "djt_auth"
CSRF_COOKIE_NAME = "djt_csrf"
COOKIE_MAX_AGE = 5 * 365 * 24 * 60 * 60
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def validate_username(username: str) -> str:
    value = (username or "").strip()
    if not USERNAME_RE.fullmatch(value):
        raise ValueError("username must be 1-32 letters, numbers, dots, dashes or underscores")
    return value


def validate_password(password: str) -> str:
    value = password or ""
    if len(value) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(value) > MAX_PASSWORD_LENGTH:
        raise ValueError("password is too long")
    return value


def hash_password(password: str) -> str:
    value = validate_password(password)
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        value.encode("utf-8"), salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_raw, r_raw, p_raw, salt_raw, digest_raw = encoded.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_raw.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_raw.encode("ascii"))
        actual = hashlib.scrypt(
            (password or "").encode("utf-8"), salt=salt,
            n=int(n_raw), r=int(r_raw), p=int(p_raw), dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def count_users(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT count(*) FROM users").fetchone()[0])


def count_admins(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "SELECT count(*) FROM users WHERE is_admin=1 AND enabled=1"
    ).fetchone()[0])


def create_user(conn: sqlite3.Connection, username: str, password: str,
                *, is_admin: bool = False) -> sqlite3.Row:
    username = validate_username(username)
    password_hash = hash_password(password)
    now = now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO users(username,password_hash,is_admin,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (username, password_hash, 1 if is_admin else 0, 1, now, now),
        )
    except sqlite3.IntegrityError:
        raise ValueError("username already exists") from None
    return conn.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()


def user_by_id(conn: sqlite3.Connection, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()


def user_by_username(conn: sqlite3.Connection, username: str):
    return conn.execute(
        "SELECT * FROM users WHERE username=? COLLATE NOCASE", ((username or "").strip(),)
    ).fetchone()


def list_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT u.id,u.username,u.is_admin,u.enabled,u.created_at,u.updated_at,
                  (SELECT count(*) FROM auth_sessions a WHERE a.user_id=u.id) AS auth_sessions
           FROM users u ORDER BY u.is_admin DESC, u.username COLLATE NOCASE"""
    ).fetchall()
    return [dict(row) for row in rows]


def authenticate(conn: sqlite3.Connection, username: str, password: str):
    row = user_by_username(conn, username)
    if row is None or not row["enabled"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return row


def create_auth_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = now_iso()
    conn.execute(
        "INSERT INTO auth_sessions(token_hash,user_id,created_at,last_seen_at) "
        "VALUES(?,?,?,?)",
        (token_hash(token), int(user_id), now, now),
    )
    return token


def user_for_token(conn: sqlite3.Connection, token: str):
    if not token:
        return None
    return conn.execute(
        """SELECT u.* FROM auth_sessions a JOIN users u ON u.id=a.user_id
           WHERE a.token_hash=? AND u.enabled=1""",
        (token_hash(token),),
    ).fetchone()


def revoke_token(conn: sqlite3.Connection, token: str) -> None:
    if token:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash(token),))


def revoke_user_sessions(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute("DELETE FROM auth_sessions WHERE user_id=?", (int(user_id),))


def set_password(conn: sqlite3.Connection, user_id: int, password: str) -> None:
    conn.execute(
        "UPDATE users SET password_hash=?, updated_at=? WHERE id=?",
        (hash_password(password), now_iso(), int(user_id)),
    )
    revoke_user_sessions(conn, user_id)


def set_enabled(conn: sqlite3.Connection, user_id: int, enabled: bool) -> None:
    conn.execute(
        "UPDATE users SET enabled=?, updated_at=? WHERE id=?",
        (1 if enabled else 0, now_iso(), int(user_id)),
    )
    if not enabled:
        revoke_user_sessions(conn, user_id)
