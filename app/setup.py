"""First-run setup token and completion state.

The token is a one-time capability for creating the first administrator. It is
kept in a protected file so a restart during setup can continue with the same
token, and it is removed permanently once an administrator exists or setup has
completed. The plaintext token is written to the container log for the operator;
it is never returned by an API.
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
import stat
from pathlib import Path

from . import accounts
from .db import get_meta, now_iso, set_meta, tx

logger = logging.getLogger("djt.setup")

TOKEN_FILE = "setup-token"
META_COMPLETE = "setup_complete"


def token_path(cfg) -> Path:
    return Path(cfg.data_dir) / TOKEN_FILE


def setup_required(conn, cfg) -> bool:
    if not getattr(cfg, "auth_required", True):
        return False
    if accounts.count_admins(conn) > 0:
        return False
    return get_meta(conn, META_COMPLETE, "0") != "1"


def _read(path: Path) -> str:
    try:
        st = path.stat()
        if not path.is_file() or st.st_mode & 0o077 or st.st_size > 256:
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, stat.S_IRWXU)
    except OSError:
        pass
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(token + "\n", encoding="utf-8")
    os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(temporary, path)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def prepare(conn, cfg) -> str | None:
    """Prepare/reuse the setup token and return its plaintext for logging."""
    path = token_path(cfg)
    if accounts.count_admins(conn) > 0:
        _remove(path)
        if get_meta(conn, META_COMPLETE, "0") != "1":
            set_meta(conn, META_COMPLETE, "1")
        return None
    if not getattr(cfg, "auth_required", True):
        _remove(path)
        return None
    if get_meta(conn, META_COMPLETE, "0") == "1":
        # A completed installation must not reopen provisioning. The normal
        # account rules keep at least one administrator, so this is a safety
        # state rather than an expected path.
        _remove(path)
        return None
    token = _read(path)
    if not token:
        token = secrets.token_urlsafe(24)
        _write(path, token)
    logger.info("initial_setup_token=%s", token)
    logger.info(
        "initial_setup_token_file=%s created_at=%s "
        "(use this token in the browser setup screen)",
        path, now_iso(),
    )
    return token


def token_matches(cfg, token: str) -> bool:
    expected = _read(token_path(cfg))
    supplied = str(token or "").strip()
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def mark_complete(conn, cfg) -> None:
    with tx(conn):
        set_meta(conn, META_COMPLETE, "1")
    _remove(token_path(cfg))


def purge_if_initialized(conn, cfg) -> None:
    if accounts.count_admins(conn) > 0:
        _remove(token_path(cfg))
        set_meta(conn, META_COMPLETE, "1")
