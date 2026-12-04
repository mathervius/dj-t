"""FastAPI application for the standalone DJ-T server (M1)."""
from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (accounts, ai_providers, catalog, commentary, director, enrichment,
               metadata, ratelimit, sessions, setup, stations, streamers, transcode)
from .config import Config
from .db import SCHEMA_VERSION, connect, init_db, now_iso, tx
from .enrich import backfill_metadata
from .playout import PlayerRegistry
from .scanner import ScanManager, recover_interrupted_scans

logger = logging.getLogger("djt.api")

DIRECT_FORMATS = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
}
TRANSCODE_FORMATS = {".flac", ".wav", ".aiff", ".aif", ".ape", ".wma"}


class ScanRequest(BaseModel):
    full: bool = False
    roots: list[str] | None = None


class QueueRequest(BaseModel):
    track_uid: str = Field(min_length=1, max_length=128)
    replace: bool = True


class AuthCredentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class BootstrapRequest(AuthCredentials):
    token: str | None = Field(default=None, max_length=256)


class SetupCompleteRequest(AuthCredentials):
    token: str = Field(min_length=1, max_length=256)
    start_scan: bool = True


class UserCreateRequest(AuthCredentials):
    is_admin: bool = False


class PasswordResetRequest(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


class UserEnabledRequest(BaseModel):
    enabled: bool


class SessionRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)


class ProgressRequest(BaseModel):
    item_id: int | None = None
    position: float = Field(default=0.0, ge=0.0, le=86400.0)


class CompleteRequest(BaseModel):
    item_id: int


class ClientEventRequest(BaseModel):
    event: str = Field(max_length=40)
    uid: str | None = Field(default=None, max_length=64)
    format: str | None = Field(default=None, max_length=20)
    position: float | None = None
    duration: float | None = None
    ready_state: int | None = None
    network_state: int | None = None
    error_code: int | None = None
    error_message: str | None = Field(default=None, max_length=300)
    src: str | None = Field(default=None, max_length=500)
    visibility: str | None = Field(default=None, max_length=20)


class StationRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    artists: list[str] | None = None
    genres: list[str] | None = None
    moods: list[str] | None = None
    era: str | None = Field(default=None, max_length=40)
    seed_type: str | None = Field(default=None, max_length=20)
    seed_value: str | None = Field(default=None, max_length=120)
    discovery: int | None = Field(default=None, ge=0, le=3)
    work_safe: str | None = Field(default=None, max_length=30)
    surprise: bool = False


class StationCreatePlayRequest(BaseModel):
    description: str = Field(min_length=1, max_length=500)
    name: str | None = Field(default=None, max_length=120)
    discovery: int | None = Field(default=None, ge=0, le=3)
    work_safe: str | None = Field(default=None, max_length=30)


class StationRefineRequest(BaseModel):
    request: str = Field(min_length=1, max_length=500)
    discovery: int | None = Field(default=None, ge=0, le=3)
    work_safe: str | None = Field(default=None, max_length=30)


class StationPlayRequest(BaseModel):
    station_id: int


class GenrePlayRequest(BaseModel):
    genre: str = Field(min_length=1, max_length=120)
    discovery: int | None = Field(default=None, ge=0, le=3)
    work_safe: str | None = Field(default=None, max_length=30)


class DjPrefsRequest(BaseModel):
    dj_enabled: bool | None = None
    frequency: str | None = Field(default=None, max_length=10)
    weather_enabled: bool | None = None
    weather_zip: str | None = Field(default=None, max_length=10)


class AICredentialRequest(BaseModel):
    target: str = Field(max_length=10)
    api_key: str | None = Field(default=None, max_length=4096)


class AITestRequest(BaseModel):
    target: str = Field(default="llm", max_length=10)
    text: str | None = Field(default=None, max_length=500)


class AIPreviewRequest(BaseModel):
    text: str | None = Field(default=None, max_length=500)


class EnrichEnqueueRequest(BaseModel):
    track_uids: list[str] | None = None
    artists: list[str] | None = None
    station_id: int | None = None
    limit: int = Field(default=20, ge=1, le=100)
    force: bool = False
    reason: str = Field(default="manual", max_length=80)


class EnrichRunRequest(BaseModel):
    limit: int = Field(default=1, ge=1, le=5)


class TrackOverrideRequest(BaseModel):
    genre: str | None = Field(default=None, max_length=120)
    subgenre: str | None = Field(default=None, max_length=120)
    families: list[str] | None = None
    moods: list[str] | None = None
    energy: float | None = Field(default=None, ge=0.0, le=1.0)
    safety_status: str | None = Field(default=None, max_length=20)
    note: str | None = Field(default=None, max_length=500)


class ArtistOverrideRequest(BaseModel):
    genres: list[str] | None = None
    families: list[str] | None = None
    moods: list[str] | None = None
    energy: float | None = Field(default=None, ge=0.0, le=1.0)
    related_artists: list[str] | None = None
    note: str | None = Field(default=None, max_length=500)


class LyricsUpdateRequest(BaseModel):
    text: str = Field(max_length=200000)
    complete: bool = True
    note: str | None = Field(default=None, max_length=500)


class SafetyOverrideRequest(BaseModel):
    safety_status: str | None = Field(default=None, max_length=20)


class MetadataBatchRequest(BaseModel):
    scope: str = Field(default="library", max_length=20)
    mode: str = Field(default="metadata", max_length=20)
    artist: str | None = Field(default=None, max_length=200)
    album: str | None = Field(default=None, max_length=300)
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
    force: bool = False


class CoverageRequest(BaseModel):
    paused: bool


def _configure_logging(level: str) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=getattr(logging, level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    else:
        root.setLevel(getattr(logging, level.upper(), logging.INFO))


def _db(cfg: Config):
    def dependency():
        conn = connect(cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    return dependency


def _parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    if not header:
        return None
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match:
        raise ValueError("invalid range")
    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        raise ValueError("invalid range")
    if start_raw:
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
    else:
        # suffix range: last N bytes
        length = int(end_raw)
        if length <= 0:
            raise ValueError("invalid range")
        start = max(0, size - length)
        end = size - 1
    if start < 0 or start >= size or end < start:
        raise ValueError("unsatisfiable range")
    return start, min(end, size - 1)


def _iter_file(path: Path, start: int, length: int, chunk_size: int = 64 * 1024):
    remaining = length
    with path.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _serve_file_range(path: Path, request: Request, media_type: str):
    size = path.stat().st_size
    try:
        byte_range = _parse_range(request.headers.get("range"), size)
    except ValueError:
        return JSONResponse(
            {"detail": "range not satisfiable"}, status_code=416,
            headers={"Content-Range": f"bytes */{size}"},
        )
    if byte_range is None:
        return StreamingResponse(
            _iter_file(path, 0, size),
            media_type=media_type,
            headers={"Content-Length": str(size), "Accept-Ranges": "bytes",
                     "Cache-Control": "no-store"},
        )
    start, end = byte_range
    length = end - start + 1
    return StreamingResponse(
        _iter_file(path, start, length),
        status_code=206,
        media_type=media_type,
        headers={"Content-Range": f"bytes {start}-{end}/{size}",
                 "Content-Length": str(length), "Accept-Ranges": "bytes",
                 "Cache-Control": "no-store"},
    )


def _ffmpeg_stream(path: Path, bitrate: str, start: float = 0.0):
    import subprocess

    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
    ]
    if start and start > 0:
        cmd += ["-ss", f"{start:.3f}", "-accurate_seek"]
    cmd += [
        "-i", str(path), "-vn", "-map_metadata", "-1",
        "-c:a", "libmp3lame", "-b:a", bitrate, "-ar", "44100", "-ac", "2",
        "-f", "mp3", "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(32 * 1024)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


def create_app(config: Config | None = None) -> FastAPI:
    cfg = config or Config.from_env()
    cfg.ensure_dirs()
    _configure_logging(os.environ.get("DJT_LOG_LEVEL", "info"))
    init_db(cfg.db_path)
    recover_interrupted_scans(cfg.db_path)
    try:
        backfill_metadata(cfg.db_path)
    except Exception:
        logger.exception("metadata_backfill_failed")

    registry = PlayerRegistry(cfg)
    scans = ScanManager(cfg)
    enrichment_manager = enrichment.EnrichmentManager(cfg)
    commentary_manager = commentary.CommentaryManager(cfg)

    # Requeue interrupted items before the first request.
    setup_token = None
    boot = connect(cfg.db_path)
    try:
        try:
            downgraded = enrichment.downgrade_unverified_external_safety(boot)
            if downgraded:
                logger.info("unverified_safety_downgraded count=%s", downgraded)
        except Exception:
            logger.exception("unverified_safety_downgrade_failed")
        recovered = sessions.recover_sessions(boot)
        if recovered:
            logger.info("recovered_sessions count=%s", recovered)
        try:
            refreshed = stations.refresh_legacy_profiles(boot)
            if refreshed:
                logger.info("station_profiles_refreshed count=%s", refreshed)
        except Exception:
            logger.exception("station_profile_refresh_failed")
        try:
            researched = stations.attach_research_profiles(boot)
            if researched:
                logger.info("station_research_profiles_attached count=%s", researched)
        except Exception:
            logger.exception("station_research_profile_attach_failed")
        try:
            revalidated = stations.revalidate_work_safe_queues(boot)
            if revalidated["rejected"]:
                logger.info(
                    "work_safe_queue_revalidated count=%s sessions=%s",
                    revalidated["rejected"], revalidated["sessions"],
                )
        except Exception:
            logger.exception("work_safe_queue_revalidation_failed")
        try:
            queued_safety = stations.enqueue_strict_station_safety_candidates(
                boot, per_station=6,
            )
            if queued_safety:
                logger.info("safety_candidates_enqueued count=%s", queued_safety)
        except Exception:
            logger.exception("safety_candidate_bootstrap_failed")
        try:
            commentary_manager.reload_ai_settings(boot)
        except Exception:
            logger.exception("ai_settings_load_failed")
        try:
            setup_token = setup.prepare(boot, cfg)
        except Exception:
            logger.exception("setup_state_prepare_failed")
    finally:
        boot.close()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if cfg.scan_on_start:
            try:
                scans.start(full=False)
            except RuntimeError:
                pass
        scans.start_daily()
        enrichment_manager.start()
        commentary_manager.start()
        yield
        scans.stop_daily()
        commentary_manager.stop()
        enrichment_manager.stop()
        registry.stop_all()

    app = FastAPI(
        title="DJ-T",
        version=cfg.version,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.state.config = cfg
    app.state.registry = registry
    app.state.scans = scans
    app.state.enrichment = enrichment_manager
    app.state.commentary = commentary_manager
    app.state.ai_previews = {}
    app.state.metadata_dashboard_cache = {"at": 0.0, "coverage": None}
    # Kept only in-process for test harnesses and not exposed through the API.
    app.state.setup_token = setup_token
    app.state.rate_limiter = ratelimit.RateLimiter()

    get_db = _db(cfg)

    def _auth_user(request: Request):
        return getattr(request.state, "auth_user", None)

    def _require_admin(request: Request):
        user = _auth_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="authentication required")
        if not user["is_admin"]:
            raise HTTPException(status_code=403, detail="admin required")
        return user

    def _set_csrf_cookie(response: Response, request: Request,
                         token: str | None = None) -> None:
        response.set_cookie(
            accounts.CSRF_COOKIE_NAME, token or secrets.token_urlsafe(32),
            max_age=accounts.COOKIE_MAX_AGE, httponly=False,
            samesite="lax", path="/", secure=request.url.scheme == "https",
        )

    def _set_auth_cookie(response: Response, request: Request, token: str) -> None:
        response.set_cookie(
            accounts.COOKIE_NAME, token, max_age=accounts.COOKIE_MAX_AGE,
            httponly=True, samesite="lax", path="/",
            secure=request.url.scheme == "https",
        )
        _set_csrf_cookie(response, request)

    def _client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def _rate_limit(scope: str, request: Request, *, limit: int, window: int,
                    consume: bool = False) -> None:
        limiter = app.state.rate_limiter
        identity = _client_key(request)
        retry = (limiter.failure if consume else limiter.retry_after)(
            scope, identity, limit=limit, window=window,
        )
        if retry:
            raise HTTPException(
                status_code=429,
                detail="too many attempts; try again later",
                headers={"Retry-After": str(retry)},
            )

    def _clear_rate_limit(scope: str, request: Request) -> None:
        app.state.rate_limiter.clear(scope, _client_key(request))

    def _session_for_request(request: Request, conn, session_id: int):
        row = sessions.session_row(conn, session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="session not found")
        user = _auth_user(request)
        if not cfg.auth_required or user is None:
            return row
        owner_id = row["user_id"] if "user_id" in row.keys() else None
        if owner_id is None:
            # Pre-ownership sessions can be adopted only when the stable client
            # name identifies this account, or when the installation still has
            # a single account. This avoids handing an old generic/admin session
            # to the first authenticated listener who guesses its id.
            if not user["is_admin"]:
                allowed = (
                    sessions.legacy_name_matches_user(row["name"], user["username"])
                    or accounts.count_users(conn) == 1
                )
                if not allowed:
                    raise HTTPException(
                        status_code=403,
                        detail="legacy session is not linked to this account",
                    )
                sessions.adopt_legacy_session(conn, session_id, int(user["id"]))
                row = sessions.session_row(conn, session_id)
        elif int(owner_id) != int(user["id"]) and not user["is_admin"]:
            raise HTTPException(status_code=403, detail="session belongs to another user")
        return row

    def _session_payload(request: Request, conn, session_id: int) -> dict:
        row = _session_for_request(request, conn, session_id)
        payload = sessions.state(conn, session_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="session not found")
        user = _auth_user(request)
        owner_id = row["user_id"] if "user_id" in row.keys() else None
        if user is not None and (
            (owner_id is not None and int(owner_id) != int(user["id"]))
            or (owner_id is None and bool(user["is_admin"]))
        ):
            payload.pop("token", None)
        return payload

    def _start_initial_admin(conn, request: Request, response: Response,
                             username: str, password: str):
        # The check and creation share an immediate write transaction so two
        # simultaneous setup requests cannot create two first administrators.
        with tx(conn):
            if accounts.count_admins(conn) > 0:
                raise HTTPException(status_code=409, detail="accounts already initialized")
            try:
                user = accounts.create_user(conn, username, password, is_admin=True)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        setup.mark_complete(conn, cfg)
        app.state.setup_token = None
        token = accounts.create_auth_session(conn, int(user["id"]))
        _set_auth_cookie(response, request, token)
        return user

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        path = request.url.path
        public = path in {
            "/api/health", "/api/auth/status", "/api/auth/bootstrap",
            "/api/auth/login",
            "/api/setup/status", "/api/setup/complete",
        }
        if (not cfg.auth_required or not path.startswith("/api/") or public):
            return await call_next(request)
        token = request.cookies.get(accounts.COOKIE_NAME)
        conn = connect(cfg.db_path)
        try:
            user = accounts.user_for_token(conn, token)
        finally:
            conn.close()
        if user is None:
            return JSONResponse(
                {"detail": "authentication required"}, status_code=401,
                headers={"WWW-Authenticate": "Cookie"},
            )
        request.state.auth_user = dict(user)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin:
                parsed = urlsplit(origin)
                host = request.headers.get("host", "")
                if not parsed.netloc or parsed.netloc != host:
                    return JSONResponse(
                        {"detail": "cross-site request rejected"}, status_code=403,
                    )
                cookie = request.cookies.get(accounts.CSRF_COOKIE_NAME, "")
                supplied = request.headers.get("x-csrf-token", "")
                if not cookie or not supplied or not hmac.compare_digest(cookie, supplied):
                    return JSONResponse(
                        {"detail": "CSRF token required"}, status_code=403,
                    )
        return await call_next(request)

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        request_id = uuid.uuid4().hex[:12]
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("http_error id=%s method=%s path=%s",
                             request_id, request.method, request.url.path)
            raise
        elapsed = (time.monotonic() - started) * 1000
        response.headers["X-Request-ID"] = request_id
        if "/audio" in request.url.path:
            logger.info(
                "audio_http id=%s path=%s status=%s ms=%.1f range=%s ua=%s "
                "length=%s content_range=%s transfer=%s",
                request_id, request.url.path, response.status_code, elapsed,
                request.headers.get("range"), request.headers.get("user-agent"),
                response.headers.get("content-length"),
                response.headers.get("content-range"),
                response.headers.get("transfer-encoding"),
            )
        logger.info(
            "http id=%s method=%s path=%s status=%s ms=%.1f",
            request_id, request.method, request.url.path, response.status_code, elapsed,
        )
        return response

    # ---- accounts ------------------------------------------------------
    def _setup_required(conn) -> bool:
        return setup.setup_required(conn, cfg)

    @app.get("/api/setup/status")
    def setup_status(conn=Depends(get_db)):
        required = _setup_required(conn)
        tracks = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
        music_dir = str(cfg.music_dir)
        return {
            "setup_required": required,
            "auth_required": cfg.auth_required,
            "token_required": required,
            "music_dir": music_dir,
            "music_exists": Path(cfg.music_dir).is_dir(),
            "tracks": int(tracks),
            "scan": scans.status(),
            "version": cfg.version,
        }

    @app.get("/api/validation/ios")
    def ios_validation(request: Request, conn=Depends(get_db)):
        """Read-only P5 compatibility contract for the released iOS client."""
        user = _auth_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="authentication required")
        return {
            "ok": True,
            "purpose": "native iOS compatibility validation for P5",
            "server_version": cfg.version,
            "schema_version": SCHEMA_VERSION,
            "auth_mode": "cookie",
            "authenticated": True,
            "user": {
                "id": int(user["id"]),
                "username": user["username"],
                "is_admin": bool(user["is_admin"]),
            },
            "contract": {
                "session_token_field": True,
                "claim_idempotent": True,
                "complete_idempotent": True,
                "stable_name_reuse": True,
                "stream_token_bearer": True,
                "browser_origin_not_required": True,
            },
            "time": now_iso(),
        }

    @app.get("/api/auth/status")
    def auth_status(request: Request, response: Response, conn=Depends(get_db)):
        token = request.cookies.get(accounts.COOKIE_NAME)
        user = accounts.user_for_token(conn, token)
        required = _setup_required(conn)
        if user is not None and not request.cookies.get(accounts.CSRF_COOKIE_NAME):
            _set_csrf_cookie(response, request)
        return {
            "auth_required": cfg.auth_required,
            "authenticated": user is not None,
            "needs_bootstrap": required,
            "setup_required": required,
            "token_required": required,
            "user": ({
                "id": int(user["id"]), "username": user["username"],
                "is_admin": bool(user["is_admin"]),
            } if user else None),
        }

    def _initial_setup_allowed(conn, request: Request, token: str) -> None:
        if not _setup_required(conn):
            raise HTTPException(status_code=409, detail="accounts already initialized")
        _rate_limit(
            "bootstrap", request, limit=cfg.bootstrap_max_attempts,
            window=cfg.bootstrap_window_seconds,
        )
        if not setup.token_matches(cfg, token):
            _rate_limit(
                "bootstrap", request, limit=cfg.bootstrap_max_attempts,
                window=cfg.bootstrap_window_seconds, consume=True,
            )
            raise HTTPException(status_code=403, detail="invalid setup token")

    @app.post("/api/auth/bootstrap")
    def auth_bootstrap(body: BootstrapRequest, request: Request, response: Response,
                       conn=Depends(get_db)):
        token = body.token or request.headers.get("x-setup-token", "")
        _initial_setup_allowed(conn, request, token)
        user = _start_initial_admin(conn, request, response, body.username, body.password)
        _clear_rate_limit("bootstrap", request)
        return {"ok": True, "user": {"id": int(user["id"]), "username": user["username"],
                                     "is_admin": True}}

    @app.post("/api/setup/complete")
    def setup_complete(body: SetupCompleteRequest, request: Request,
                       response: Response, conn=Depends(get_db)):
        _initial_setup_allowed(conn, request, body.token)
        user = _start_initial_admin(conn, request, response, body.username, body.password)
        _clear_rate_limit("bootstrap", request)
        if body.start_scan:
            try:
                scans.start(full=False)
            except RuntimeError:
                pass
            except Exception:
                logger.exception("setup_scan_start_failed")
        return {
            "ok": True,
            "user": {
                "id": int(user["id"]), "username": user["username"],
                "is_admin": True,
            },
            "setup_required": False,
            "scan_started": bool(body.start_scan),
        }

    @app.post("/api/auth/login")
    def auth_login(body: AuthCredentials, request: Request, response: Response,
                   conn=Depends(get_db)):
        _rate_limit(
            "login", request, limit=cfg.login_max_attempts,
            window=cfg.login_window_seconds,
        )
        user = accounts.authenticate(conn, body.username, body.password)
        if user is None:
            _rate_limit(
                "login", request, limit=cfg.login_max_attempts,
                window=cfg.login_window_seconds, consume=True,
            )
            raise HTTPException(status_code=401, detail="invalid username or password")
        _clear_rate_limit("login", request)
        token = accounts.create_auth_session(conn, int(user["id"]))
        _set_auth_cookie(response, request, token)
        return {"ok": True, "user": {"id": int(user["id"]), "username": user["username"],
                                     "is_admin": bool(user["is_admin"])}}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response, conn=Depends(get_db)):
        token = request.cookies.get(accounts.COOKIE_NAME)
        accounts.revoke_token(conn, token)
        response.delete_cookie(accounts.COOKIE_NAME, path="/")
        response.delete_cookie(accounts.CSRF_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.post("/api/auth/password")
    def auth_change_password(body: PasswordChangeRequest, request: Request,
                             response: Response, conn=Depends(get_db)):
        user = _auth_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="authentication required")
        if accounts.authenticate(
            conn, user["username"], body.current_password
        ) is None:
            raise HTTPException(status_code=400, detail="current password is incorrect")
        try:
            accounts.set_password(conn, int(user["id"]), body.new_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # set_password revokes every login session for safety; keep this device
        # signed in with a fresh cookie after the change.
        token = accounts.create_auth_session(conn, int(user["id"]))
        _set_auth_cookie(response, request, token)
        return {"ok": True}

    @app.get("/api/admin/users")
    def admin_users(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        return {"items": accounts.list_users(conn)}

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(body: UserCreateRequest, request: Request,
                          conn=Depends(get_db)):
        _require_admin(request)
        try:
            user = accounts.create_user(
                conn, body.username, body.password, is_admin=body.is_admin
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"id": int(user["id"]), "username": user["username"],
                "is_admin": bool(user["is_admin"]), "enabled": True}

    @app.post("/api/admin/users/{user_id}/password")
    def admin_reset_password(user_id: int, body: PasswordResetRequest,
                             request: Request, conn=Depends(get_db)):
        _require_admin(request)
        if accounts.user_by_id(conn, user_id) is None:
            raise HTTPException(status_code=404, detail="user not found")
        try:
            accounts.set_password(conn, user_id, body.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/admin/users/{user_id}/enabled")
    def admin_set_enabled(user_id: int, body: UserEnabledRequest,
                          request: Request, conn=Depends(get_db)):
        admin = _require_admin(request)
        target = accounts.user_by_id(conn, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        if int(target["id"]) == int(admin["id"]) and not body.enabled:
            raise HTTPException(status_code=400, detail="cannot disable your own account")
        if (not body.enabled and target["is_admin"]
                and accounts.count_admins(conn) <= 1):
            raise HTTPException(status_code=400, detail="at least one enabled admin is required")
        accounts.set_enabled(conn, user_id, body.enabled)
        return {"ok": True, "enabled": body.enabled}

    @app.post("/api/admin/users/{user_id}/revoke-sessions")
    def admin_revoke_sessions(user_id: int, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        if accounts.user_by_id(conn, user_id) is None:
            raise HTTPException(status_code=404, detail="user not found")
        accounts.revoke_user_sessions(conn, user_id)
        return {"ok": True}

    @app.delete("/api/admin/users/{user_id}")
    def admin_delete_user(user_id: int, request: Request, conn=Depends(get_db)):
        admin = _require_admin(request)
        target = accounts.user_by_id(conn, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        if int(target["id"]) == int(admin["id"]):
            raise HTTPException(status_code=400, detail="cannot delete your own account")
        if target["is_admin"] and accounts.count_admins(conn) <= 1:
            raise HTTPException(status_code=400, detail="at least one enabled admin is required")
        with conn:
            accounts.revoke_user_sessions(conn, user_id)
            conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        return {"ok": True}

    # ---- health / stats ------------------------------------------------
    @app.get("/api/health")
    def health():
        ffmpeg = shutil.which("ffmpeg")
        db_ok = False
        tracks = 0
        try:
            conn = connect(cfg.db_path)
            try:
                conn.execute("SELECT 1").fetchone()
                tracks = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
                db_ok = True
            finally:
                conn.close()
        except Exception:
            logger.exception("health_db_failed")
        music_ok = cfg.music_dir.exists()
        healthy = db_ok and bool(ffmpeg) and music_ok
        payload = {
            "status": "ok" if healthy else "degraded",
            "version": cfg.version,
            "database": db_ok,
            "ffmpeg": bool(ffmpeg),
            "music_dir": str(cfg.music_dir),
            "music_exists": music_ok,
            "tracks": tracks,
            "enrichment": {
                "enabled": enrichment_manager.enabled,
                "online": cfg.enrich_online,
            },
            "commentary": {
                "enabled": bool(getattr(commentary_manager, "enabled", False)),
                "tts_configured": bool(getattr(commentary_manager, "tts", None)),
                "weather_zip": getattr(commentary_manager, "weather_zip", ""),
            },
            "time": now_iso(),
        }
        return JSONResponse(payload, status_code=200 if healthy else 503)

    @app.get("/api/stats")
    def stats(conn=Depends(get_db)):
        return catalog.stats(conn)

    # ---- catalog -------------------------------------------------------
    @app.get("/api/tracks")
    def tracks(
        q: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        genre: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: str = "artist",
        conn=Depends(get_db),
    ):
        return catalog.search_tracks(
            conn, q=q, artist=artist, album=album, genre=genre,
            limit=limit, offset=offset, sort=sort,
        )

    @app.get("/api/tracks/{uid}")
    def track(uid: str, conn=Depends(get_db)):
        item = catalog.get_track(conn, uid)
        if item is None:
            raise HTTPException(status_code=404, detail="track not found")
        return item

    @app.get("/api/artists")
    def artists(q: str | None = None, limit: int = 100, offset: int = 0,
                conn=Depends(get_db)):
        return catalog.list_artists(conn, q=q, limit=limit, offset=offset)

    @app.get("/api/albums")
    def albums(artist: str | None = None, q: str | None = None, limit: int = 100,
               offset: int = 0, conn=Depends(get_db)):
        return catalog.list_albums(conn, artist=artist, q=q, limit=limit, offset=offset)

    @app.get("/api/genres")
    def genres(limit: int = 200, offset: int = 0, conn=Depends(get_db)):
        return catalog.list_genres(conn, limit=limit, offset=offset)

    @app.get("/api/artwork/{artwork_id}")
    def artwork(artwork_id: int, conn=Depends(get_db)):
        row = catalog.get_artwork(conn, artwork_id)
        if row is None or not os.path.isfile(row["path"]):
            raise HTTPException(status_code=404, detail="artwork not found")
        return FileResponse(
            row["path"],
            media_type=row["mime"] or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=86400",
                     "ETag": f'"{row["sha1"]}"'},
        )

    @app.get("/api/tracks/{uid}/artwork")
    def track_artwork(uid: str, conn=Depends(get_db)):
        item = catalog.get_track(conn, uid)
        if item is None or not item.get("artwork_id"):
            raise HTTPException(status_code=404, detail="artwork not found")
        return RedirectResponse(f"/api/artwork/{item['artwork_id']}", status_code=307)

    # ---- audio (M1 verification endpoint) ------------------------------
    @app.get("/api/tracks/{uid}/audio")
    def track_audio(uid: str, request: Request, start: float | None = None,
                    conn=Depends(get_db)):
        row = catalog.get_track_row(conn, uid)
        if row is None or not row["available"]:
            raise HTTPException(status_code=404, detail="track not found")
        path = Path(row["path"]).resolve()
        music_root = cfg.music_dir.resolve()
        if not str(path).startswith(str(music_root) + os.sep) or not path.is_file():
            raise HTTPException(status_code=404, detail="file not found")
        ext = path.suffix.lower()
        if ext in DIRECT_FORMATS:
            return _serve_file_range(path, request, DIRECT_FORMATS[ext])
        # Safari aborts a chunked, Content-Length-less MP3 response. Serve a
        # completed finite MP3 with Range/Content-Length semantics instead.
        try:
            cached = transcode.ensure(
                cfg, uid=uid, path=str(path), fmt=row["format"],
            )
        except Exception as exc:
            logger.exception("transcode_failed uid=%s", uid)
            raise HTTPException(status_code=503, detail="transcode failed") from exc
        return _serve_file_range(cached, request, "audio/mpeg")

    @app.get("/api/commentary/{segment_id}/audio")
    def commentary_audio(segment_id: int, request: Request, conn=Depends(get_db)):
        row = commentary.segment(conn, segment_id)
        if row is None:
            raise HTTPException(status_code=404, detail="commentary not found")
        path = Path(row["audio_path"]).resolve()
        cache_root = (Path(cfg.data_dir) / "commentary-cache").resolve()
        if not str(path).startswith(str(cache_root) + os.sep) or not path.is_file():
            raise HTTPException(status_code=404, detail="commentary audio not found")
        return _serve_file_range(path, request, "audio/mpeg")

    # ---- scanning ------------------------------------------------------
    @app.post("/api/scan")
    def start_scan(body: ScanRequest | None = None):
        body = body or ScanRequest()
        try:
            return scans.start(full=body.full, roots=body.roots)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/scan/status")
    def scan_status():
        return scans.status()

    # ---- sessions ------------------------------------------------------
    @app.post("/api/sessions", status_code=201)
    def new_session(request: Request, body: SessionRequest | None = None,
                    conn=Depends(get_db)):
        body = body or SessionRequest()
        user = _auth_user(request)
        user_id = int(user["id"]) if user is not None else None
        reclaimed = sessions.reclaim_stale_sessions(
            conn, minutes=int(getattr(cfg, "session_stale_minutes", 30)),
        )
        for sid in reclaimed:
            registry.stop(sid)
        # A stable client name lets the iPhone/iPad reclaim its previous
        # playback session after a restart instead of consuming another slot.
        existing = sessions.reusable_session(conn, body.name, user_id)
        if (existing is not None and user_id is not None
                and existing["user_id"] is None and user is not None
                and not user["is_admin"]
                and not sessions.legacy_name_matches_user(existing["name"], user["username"])
                and accounts.count_users(conn) != 1):
            existing = None
        if existing is not None:
            if user_id is not None and existing["user_id"] is None:
                sessions.adopt_legacy_session(conn, int(existing["id"]), user_id)
            return sessions.session_brief(existing)
        active_streams = conn.execute(
            "SELECT count(*) FROM sessions WHERE state='playing'"
        ).fetchone()[0]
        if active_streams >= cfg.max_sessions:
            raise HTTPException(
                status_code=429,
                detail="All playback streams are in use. Stop an active stream and retry.",
            )
        return sessions.create_session(conn, body.name, user_id)

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: int, request: Request, conn=Depends(get_db)):
        return _session_payload(request, conn, session_id)

    @app.get("/api/sessions/{session_id}/dj")
    def session_dj(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        return commentary.comment_status(conn, session_id)

    @app.patch("/api/sessions/{session_id}/dj")
    def update_session_dj(session_id: int, body: DjPrefsRequest, request: Request,
                          conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        try:
            commentary.update_prefs(
                conn, session_id,
                dj_enabled=body.dj_enabled,
                frequency=body.frequency,
                weather_enabled=body.weather_enabled,
                weather_zip=body.weather_zip,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return commentary.comment_status(conn, session_id)

    @app.get("/api/commentary/status")
    def commentary_status(conn=Depends(get_db)):
        return {
            "enabled": bool(getattr(commentary_manager, "enabled", False)),
            "prepared": commentary_manager.prepared,
            "last_event": commentary_manager.last_event,
            "last_error": commentary_manager.last_error,
            "tts": getattr(commentary_manager.tts, "last_label", getattr(commentary_manager.tts, "label", None)),
            "provider_usage": commentary.provider_usage(conn),
        }

    @app.post("/api/sessions/{session_id}/queue")
    def queue_track(session_id: int, body: QueueRequest, request: Request,
                    conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        try:
            sessions.enqueue(conn, session_id, body.track_uid, replace=body.replace)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if body.replace:
            registry.skip(session_id)
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/skip")
    def skip(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        sessions.skip_current(conn, session_id)
        registry.skip(session_id)
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/play")
    def play(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        sessions.set_state(conn, session_id, "playing")
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/pause")
    def pause(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        sessions.set_state(conn, session_id, "paused")
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/stop")
    def stop(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        sessions.stop_session(conn, session_id)
        registry.stop(session_id)
        return _session_payload(request, conn, session_id)

    # ---- client-paced playback (primary PWA path) ----------------------
    @app.post("/api/sessions/{session_id}/claim")
    def claim(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        item = sessions.claim_next(conn, session_id)
        if item is not None:
            sessions.set_state(conn, session_id, "playing")
        state = _session_payload(request, conn, session_id)
        # Prefetch the next non-direct track while the current one is playing.
        for queued in state.get("queue", []):
            if queued.get("status") == "queued" and queued.get("path"):
                transcode.warm_async(
                    cfg, uid=queued["uid"], path=queued["path"], fmt=queued.get("format"),
                )
                break
        return state

    @app.post("/api/sessions/{session_id}/previous")
    def previous(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        previous = sessions.previous_track(conn, session_id)
        state = _session_payload(request, conn, session_id)
        if previous is None:
            return {"previous": False, **state}
        item = sessions.claim_next(conn, session_id)
        return {"previous": item is not None, **_session_payload(request, conn, session_id)}

    @app.post("/api/sessions/{session_id}/progress")
    def progress(session_id: int, body: ProgressRequest, request: Request,
                 conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        ok = sessions.update_progress(conn, session_id, body.item_id, body.position)
        return {"ok": ok}

    @app.post("/api/sessions/{session_id}/complete")
    def complete(session_id: int, body: CompleteRequest, request: Request,
                 conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        sessions.complete(conn, session_id, body.item_id, "played")
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/client-event")
    def client_event(session_id: int, body: ClientEventRequest, request: Request,
                     conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        logger.info(
            "client_event session=%s event=%s uid=%s format=%s pos=%s duration=%s "
            "ready=%s network=%s error=%s src=%s visibility=%s",
            session_id, body.event, body.uid, body.format, body.position,
            body.duration, body.ready_state, body.network_state,
            f"{body.error_code}:{body.error_message}" if body.error_code else None,
            body.src, body.visibility,
        )
        return {"ok": True}

    # ---- continuous stream --------------------------------------------
    @app.get("/stream/{token}")
    def stream(token: str, conn=Depends(get_db)):
        session = sessions.session_by_token(conn, token)
        if session is None:
            raise HTTPException(status_code=404, detail="stream not found")
        session_id = int(session["id"])
        sessions.set_state(conn, session_id, "playing")
        player = registry.attach(session_id)

        def generate():
            try:
                while not player.stopped():
                    chunk = player.get(timeout=0.5)
                    if chunk is None:
                        continue
                    yield chunk
            finally:
                registry.detach(session_id, player)

        return StreamingResponse(
            generate(),
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Accept-Ranges": "none",
                "Content-Type": "audio/mpeg",
            },
        )

    def _enqueue_station_context(conn, session_id: int, station_id: int) -> None:
        """Bounded, DB-only enrichment priority for an active station."""
        try:
            station = stations.station_row(conn, station_id)
            if station is None:
                return
            for name in stations._load_profile(station).get("artists", [])[:4]:
                enrichment.enqueue(
                    conn, "artist", enrichment.artist_key(name), priority=80,
                    reason="station_seed", queue_max=cfg.enrich_queue_max,
                )
            state = sessions.state(conn, session_id)
            uids = []
            if state.get("current"):
                uids.append(state["current"]["uid"])
            uids.extend(item["uid"] for item in state.get("queue", []))
            enrichment.enqueue_tracks(
                conn, uids, priority=60, reason="active_station",
                limit=12, queue_max=cfg.enrich_queue_max,
            )
        except Exception:
            logger.exception("station_enqueue_failed session=%s", session_id)

    # ---- stations ------------------------------------------------------
    @app.get("/api/stations")
    def get_stations(conn=Depends(get_db)):
        return {"items": stations.list_stations(conn)}
    @app.get("/api/artists/similar")
    def similar_artists(
        artist: str, discovery: int = 0, limit: int = 20,
        conn=Depends(get_db),
    ):
        items = director.similar_artists(
            conn, [artist], discovery=max(0, min(3, discovery)),
            limit=max(1, min(50, limit)),
        )
        return {
            "artist": artist,
            "items": items,
            "method": director.SIMILARITY_METHOD,
            "version": director.SIMILARITY_VERSION,
        }

    @app.get("/api/artists/similarity")
    def artist_similarity(artist: str, candidate: str, conn=Depends(get_db)):
        return director.explain_similarity(conn, artist, candidate)


    @app.post("/api/stations", status_code=201)
    def create_station(body: StationRequest, conn=Depends(get_db)):
        if not (body.description or body.artists or body.genres or body.moods
                or (body.seed_type and body.seed_value) or body.surprise):
            raise HTTPException(status_code=400, detail="description or a seed is required")
        if body.seed_type and body.seed_type not in {"artist", "genre", "mood", "mixed"}:
            raise HTTPException(status_code=400, detail="invalid seed_type")
        try:
            station = stations.create_station(
                conn,
                name=body.name,
                description=body.description,
                artists=body.artists,
                genres=body.genres,
                moods=body.moods,
                era=body.era,
                seed_type=body.seed_type,
                seed_value=body.seed_value,
                discovery=body.discovery,
                work_safe=body.work_safe,
                surprise=body.surprise,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Seed-artist research is background only; station creation and playback
        # never wait for it.
        for name in station.get("artists", [])[:4]:
            enrichment.enqueue(
                conn, "artist", enrichment.artist_key(name), priority=70,
                reason="station_seed", queue_max=cfg.enrich_queue_max,
            )
        return station

    @app.get("/api/stations/{station_id}")
    def get_station(station_id: int, conn=Depends(get_db)):
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        return stations.station_payload(conn, row, include_safety=True)

    @app.patch("/api/stations/{station_id}")
    def update_station(station_id: int, body: StationRequest, conn=Depends(get_db)):
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        if body.seed_type and body.seed_type not in {"artist", "genre", "mood", "mixed"}:
            raise HTTPException(status_code=400, detail="invalid seed_type")
        session_ids = [
            int(r["id"]) for r in conn.execute(
                "SELECT id FROM sessions WHERE station_id=?", (station_id,)
            ).fetchall()
        ]
        rename_only = bool(body.name is not None) and not any((
            body.description, body.artists, body.genres, body.moods, body.era,
            body.seed_type, body.seed_value, body.discovery, body.work_safe,
        ))
        try:
            result = stations.update_station(
                conn, station_id,
                name=body.name,
                description=body.description,
                artists=body.artists,
                genres=body.genres,
                moods=body.moods,
                era=body.era,
                seed_type=body.seed_type,
                seed_value=body.seed_value,
                discovery=body.discovery,
                work_safe=body.work_safe,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not rename_only:
            for sid in session_ids:
                registry.skip(sid)
        return result

    @app.post("/api/stations/{station_id}/refine")
    def refine_station(station_id: int, body: StationRefineRequest,
                       conn=Depends(get_db)):
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        try:
            return stations.refine_station(
                conn, station_id, body.request,
                discovery=body.discovery, work_safe=body.work_safe,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/stations/{station_id}", status_code=204)
    def delete_station(station_id: int, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        session_ids = stations.delete_station(conn, station_id)
        for sid in session_ids:
            registry.stop(sid)
        return None

    @app.get("/api/stations/{station_id}/playlist")
    def station_playlist(station_id: int, count: int = 50, conn=Depends(get_db)):
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        count = max(1, min(200, count))
        return stations.playlist(conn, row, count)

    @app.get("/api/stations/{station_id}/safety")
    def station_safety(station_id: int, conn=Depends(get_db)):
        row = stations.station_row(conn, station_id)
        if row is None:
            raise HTTPException(status_code=404, detail="station not found")
        return stations.station_safety(conn, row)

    @app.get("/api/safety/report")
    def safety_report(conn=Depends(get_db)):
        return stations.catalog_safety(conn)

    # ---- session station controls --------------------------------------
    @app.post("/api/sessions/{session_id}/genre")
    def play_genre(session_id: int, body: GenrePlayRequest, request: Request,
                   conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        try:
            stations.start_genre_station(
                conn, session_id, body.genre,
                discovery=body.discovery, work_safe=body.work_safe,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # This is a station change: the client will claim the new current track.
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/station")
    def play_station(session_id: int, body: StationPlayRequest, request: Request,
                     conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        try:
            stations.start_station(conn, session_id, body.station_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        _enqueue_station_context(conn, session_id, body.station_id)
        registry.skip(session_id)
        return _session_payload(request, conn, session_id)

    @app.post("/api/sessions/{session_id}/station/create", status_code=201)
    def create_and_play_station(session_id: int, body: StationCreatePlayRequest,
                                request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        try:
            station = stations.create_station(
                conn,
                name=body.name,
                description=body.description,
                discovery=body.discovery,
                work_safe=body.work_safe,
            )
            stations.start_station(conn, session_id, int(station["id"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _enqueue_station_context(conn, session_id, int(station["id"]))
        registry.skip(session_id)
        return {"station": station, "session": _session_payload(request, conn, session_id)}

    @app.delete("/api/sessions/{session_id}/station")
    def leave_station(session_id: int, request: Request, conn=Depends(get_db)):
        _session_for_request(request, conn, session_id)
        stations.leave_station(conn, session_id)
        registry.skip(session_id)
        return _session_payload(request, conn, session_id)

    # ---- enrichment ----------------------------------------------------
    @app.get("/api/enrichment/status")
    def enrichment_status(conn=Depends(get_db)):
        payload = enrichment.status(conn)
        payload["worker"] = {
            "enabled": enrichment_manager.enabled,
            "online": cfg.enrich_online,
            "running": bool(
                enrichment_manager._thread is not None
                and enrichment_manager._thread.is_alive()
            ),
            "last_run": enrichment_manager.last_run,
            "last_result": enrichment_manager.last_result,
            "last_error": enrichment_manager.last_error,
            "daily_budget": cfg.enrich_daily_requests,
            "queue_max": cfg.enrich_queue_max,
        }
        return payload

    @app.get("/api/enrichment/track/{uid}")
    def enrichment_track(uid: str, conn=Depends(get_db)):
        try:
            return enrichment.provenance(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/enrichment/artist")
    def enrichment_artist(name: str, conn=Depends(get_db)):
        result = enrichment.artist_provenance(conn, name)
        if result.get("status") == "missing":
            raise HTTPException(status_code=404, detail="artist not enriched")
        return result

    @app.post("/api/enrichment/enqueue")
    def enrichment_enqueue(body: EnrichEnqueueRequest, conn=Depends(get_db)):
        uids = list(body.track_uids or [])
        added = 0
        for artist in body.artists or []:
            added += int(enrichment.enqueue(
                conn, "artist", enrichment.artist_key(artist),
                priority=80, reason=body.reason, force=body.force,
                queue_max=cfg.enrich_queue_max,
            ))
        if body.station_id is not None:
            rows = conn.execute(
                """SELECT t.uid FROM queue_items qi JOIN tracks t ON t.id=qi.track_id
                   JOIN sessions s ON s.id=qi.session_id
                   WHERE s.station_id=? AND qi.status IN ('queued','playing')
                   LIMIT ?""",
                (body.station_id, body.limit),
            ).fetchall()
            uids.extend(row["uid"] for row in rows)
        added += enrichment.enqueue_tracks(
            conn, uids, priority=60, reason=body.reason, force=body.force,
            limit=body.limit, queue_max=cfg.enrich_queue_max,
        )
        return {"enqueued": added, "queue": enrichment.status(conn)["queue"]}

    @app.post("/api/enrichment/run")
    def enrichment_run(body: EnrichRunRequest, conn=Depends(get_db)):
        # Admin/debug helper. It performs bounded research in this request but
        # playback uses separate connections/threads and never waits for it.
        result = enrichment_manager.process_pending(conn, limit=body.limit)
        return {"result": result, "status": enrichment.status(conn)}

    @app.put("/api/enrichment/track/{uid}")
    def enrichment_track_override(uid: str, body: TrackOverrideRequest,
                                  conn=Depends(get_db)):
        try:
            return enrichment.set_track_override(
                conn, uid, body.model_dump(exclude_none=True)
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/enrichment/track/{uid}")
    def enrichment_track_clear(uid: str, conn=Depends(get_db)):
        try:
            return enrichment.clear_track_override(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/enrichment/artist")
    def enrichment_artist_override(name: str, body: ArtistOverrideRequest,
                                   conn=Depends(get_db)):
        return enrichment.set_artist_override(
            conn, name, body.model_dump(exclude_none=True)
        )

    @app.delete("/api/enrichment/artist")
    def enrichment_artist_clear(name: str, conn=Depends(get_db)):
        return enrichment.clear_artist_override(conn, name)

    # ---- admin AI providers --------------------------------------------
    @app.get("/api/admin/ai/settings")
    def admin_ai_settings(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        return ai_providers.public_settings(conn, cfg)

    @app.put("/api/admin/ai/settings")
    def admin_ai_settings_update(body: dict, request: Request,
                                 conn=Depends(get_db)):
        _require_admin(request)
        try:
            ai_providers.save_settings(
                conn, body if isinstance(body, dict) else {}, cfg,
            )
            commentary_manager.reload_ai_settings(conn)
            if commentary_manager.enabled:
                commentary_manager.start()
        except ai_providers.EnvironmentOverrideError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return ai_providers.public_settings(conn, cfg)

    @app.post("/api/admin/ai/credential")
    def admin_ai_credential(body: AICredentialRequest, request: Request,
                            conn=Depends(get_db)):
        _require_admin(request)
        if body.target not in {"llm", "tts"}:
            raise HTTPException(status_code=400, detail="invalid credential target")
        loaded = ai_providers.load_settings(conn, cfg)
        if f"{body.target}.key_file" in loaded["managed"]:
            raise HTTPException(
                status_code=409,
                detail=f"{body.target}.key_file is controlled by an environment variable",
            )
        try:
            path = ai_providers.save_secret(cfg, body.target, body.api_key)
            ai_providers.set_key_file(conn, body.target, path)
            commentary_manager.reload_ai_settings(conn)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return ai_providers.public_settings(conn, cfg)

    @app.get("/api/admin/ai/models")
    def admin_ai_models(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        loaded = ai_providers.load_settings(conn, cfg)
        return ai_providers.discover_models(loaded["settings"], cfg)

    @app.get("/api/admin/ai/voices")
    def admin_ai_voices(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        loaded = ai_providers.load_settings(conn, cfg)
        return ai_providers.discover_voices(loaded["settings"], cfg)

    @app.post("/api/admin/ai/test")
    def admin_ai_test(body: AITestRequest, request: Request,
                      conn=Depends(get_db)):
        _require_admin(request)
        loaded = ai_providers.load_settings(conn, cfg)
        if body.target == "llm":
            return ai_providers.test_llm(loaded["settings"], cfg)
        if body.target == "tts":
            return ai_providers.test_tts(
                loaded["settings"], cfg, body.text or "This is a DJ-T voice test.",
            )
        raise HTTPException(status_code=400, detail="invalid test target")

    @app.post("/api/admin/ai/preview")
    def admin_ai_preview(body: AIPreviewRequest, request: Request,
                         conn=Depends(get_db)):
        _require_admin(request)
        loaded = ai_providers.load_settings(conn, cfg)
        try:
            path, duration = ai_providers.preview_tts(
                loaded["settings"], cfg, body.text or "This is a DJ-T voice test.",
            )
        except (ai_providers.ProviderError, Exception) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        token = uuid.uuid4().hex
        app.state.ai_previews[token] = str(path)
        # Keep the in-memory preview map bounded.
        if len(app.state.ai_previews) > 20:
            for old in list(app.state.ai_previews)[:len(app.state.ai_previews) - 20]:
                app.state.ai_previews.pop(old, None)
        return {"audio_url": f"/api/admin/ai/preview/{token}", "duration": duration}

    @app.get("/api/admin/ai/preview/{token}")
    def admin_ai_preview_audio(token: str, request: Request):
        _require_admin(request)
        path = app.state.ai_previews.get(token)
        if not path or not Path(path).is_file():
            raise HTTPException(status_code=404, detail="preview not found")
        return FileResponse(path, media_type="audio/mpeg")

    # ---- admin metadata control center ---------------------------------
    @app.get("/api/admin/streamers")
    def admin_streamers(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        return streamers.dashboard(conn, cfg)

    @app.get("/api/admin/metadata/status")
    def admin_metadata_status(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        return metadata.status(conn)

    @app.get("/api/admin/metadata/dashboard")
    def admin_metadata_dashboard(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        cache = getattr(app.state, "metadata_dashboard_cache", None)
        return metadata.dashboard(conn, cfg, enrichment_manager, cache)

    @app.get("/api/admin/metadata/artists")
    def admin_metadata_artists(request: Request, q: str | None = None,
                               limit: int = 100, offset: int = 0,
                               conn=Depends(get_db)):
        _require_admin(request)
        return metadata.artists(conn, q=q, limit=limit, offset=offset)

    @app.get("/api/admin/metadata/artist")
    def admin_metadata_artist(request: Request, name: str, conn=Depends(get_db)):
        _require_admin(request)
        return metadata.artist_detail(conn, name)

    @app.get("/api/admin/metadata/albums")
    def admin_metadata_albums(request: Request, artist: str | None = None,
                              q: str | None = None, limit: int = 100,
                              offset: int = 0, conn=Depends(get_db)):
        _require_admin(request)
        return metadata.albums(conn, artist=artist, q=q, limit=limit, offset=offset)

    @app.get("/api/admin/metadata/tracks")
    def admin_metadata_tracks(request: Request, artist: str | None = None,
                              album: str | None = None, q: str | None = None,
                              limit: int = 100, offset: int = 0,
                              sort: str = "artist", conn=Depends(get_db)):
        _require_admin(request)
        return metadata.tracks(
            conn, artist=artist, album=album, q=q, limit=limit,
            offset=offset, sort=sort,
        )

    @app.get("/api/admin/metadata/tracks/{uid}")
    def admin_metadata_track(request: Request, uid: str, conn=Depends(get_db)):
        _require_admin(request)
        try:
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/admin/metadata/tracks/{uid}")
    def admin_metadata_track_update(uid: str, body: TrackOverrideRequest,
                                    request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            result = metadata.save_track_metadata(
                conn, uid, body.model_dump(exclude_none=True),
            )
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/admin/metadata/tracks/{uid}")
    def admin_metadata_track_clear(uid: str, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.clear_track_metadata(conn, uid)
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/admin/metadata/tracks/{uid}/safety")
    def admin_metadata_safety(uid: str, body: SafetyOverrideRequest,
                              request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.set_safety_override(conn, uid, body.safety_status)
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/admin/metadata/tracks/{uid}/lyrics")
    def admin_metadata_lyrics(uid: str, body: LyricsUpdateRequest,
                              request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.save_lyrics(
                conn, uid, body.text, complete=body.complete, note=body.note,
            )
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/admin/metadata/tracks/{uid}/lyrics")
    def admin_metadata_lyrics_clear(uid: str, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.clear_lyrics(conn, uid)
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/admin/metadata/tracks/{uid}/lyrics/import")
    def admin_metadata_lyrics_import(uid: str, request: Request,
                                     conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.import_local_lyrics(conn, uid)
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/admin/metadata/tracks/{uid}/lyrics/fetch")
    def admin_metadata_lyrics_fetch(uid: str, request: Request,
                                    force: bool = False, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.fetch_lyrics(
                conn, uid, cfg, enrichment_manager.gate, force=force,
            )
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/admin/metadata/tracks/{uid}/reclassify")
    def admin_metadata_reclassify(uid: str, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        try:
            metadata.reclassify(conn, uid)
            return metadata.track_detail(conn, uid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/admin/metadata/tracks/{uid}/enrich")
    def admin_metadata_enrich_track(uid: str, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        row = conn.execute("SELECT uid FROM tracks WHERE uid=?", (uid,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="track not found")
        return metadata.enqueue_track_job(
            conn, uid, queue_max=cfg.enrich_queue_max,
        )

    @app.put("/api/admin/metadata/artist")
    def admin_metadata_artist_update(body: ArtistOverrideRequest, name: str,
                                     request: Request, conn=Depends(get_db)):
        _require_admin(request)
        return metadata.save_artist_metadata(
            conn, name, body.model_dump(exclude_none=True),
        )

    @app.delete("/api/admin/metadata/artist")
    def admin_metadata_artist_clear(name: str, request: Request,
                                    conn=Depends(get_db)):
        _require_admin(request)
        return metadata.clear_artist_metadata(conn, name)

    @app.post("/api/admin/metadata/batch")
    def admin_metadata_batch(body: MetadataBatchRequest, request: Request,
                             conn=Depends(get_db)):
        _require_admin(request)
        return metadata.batch(
            conn, scope=body.scope, mode=body.mode, artist=body.artist,
            album=body.album, after_id=body.after_id, limit=body.limit,
            force=body.force, queue_max=cfg.enrich_queue_max,
        )

    @app.get("/api/admin/metadata/jobs")
    def admin_metadata_jobs(request: Request, scope: str | None = None,
                            artist: str | None = None, album: str | None = None,
                            limit: int = 20, conn=Depends(get_db)):
        _require_admin(request)
        from . import jobs
        return {"items": jobs.list_jobs(
            conn, scope=scope, artist=artist, album=album, limit=limit,
        )}

    @app.get("/api/admin/metadata/jobs/{job_id}")
    def admin_metadata_job(job_id: int, request: Request, conn=Depends(get_db)):
        _require_admin(request)
        from . import jobs
        job = jobs.serialize(conn, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.post("/api/admin/metadata/coverage")
    def admin_metadata_coverage(body: CoverageRequest, request: Request,
                                conn=Depends(get_db)):
        _require_admin(request)
        if body.paused:
            metadata.pause_coverage(conn)
        else:
            metadata.resume_coverage(conn)
        return metadata.status(conn)

    @app.post("/api/admin/metadata/retry")
    def admin_metadata_retry(request: Request, conn=Depends(get_db)):
        _require_admin(request)
        metadata.retry_failed(conn)
        return metadata.status(conn)

    # ---- static PWA ----------------------------------------------------
    if cfg.static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(cfg.static_dir)), name="static")

    @app.get("/")
    def index():
        target = cfg.static_dir / "index.html"
        if not target.is_file():
            return JSONResponse({"detail": "UI not installed"}, status_code=503)
        return FileResponse(target)

    @app.get("/manifest.webmanifest")
    def manifest():
        target = cfg.static_dir / "manifest.webmanifest"
        if not target.is_file():
            raise HTTPException(status_code=404, detail="manifest not found")
        return FileResponse(target, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        target = cfg.static_dir / "sw.js"
        if not target.is_file():
            raise HTTPException(status_code=404, detail="service worker not found")
        return FileResponse(target, media_type="application/javascript")

    return app
