"""Finite MP3 transcode cache.

Safari aborted the chunked, length-less FLAC transcode response. A completed
file gives Safari the same Content-Length/Range semantics as a normal MP3 while
retaining consistent output for other formats. This is derived data, never a
music-library write.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger("djt.transcode")

MAX_CACHE_BYTES = 2 * 1024 * 1024 * 1024
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="djt-transcode")


def cache_dir(config) -> Path:
    path = Path(config.data_dir) / "transcode-cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _key(path: Path, uid: str, bitrate: str) -> str:
    st = path.stat()
    return f"{uid}-{st.st_mtime_ns}-{st.st_size}-{bitrate}.mp3"


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def prune(config, max_bytes: int = MAX_CACHE_BYTES) -> None:
    directory = cache_dir(config)
    files = [p for p in directory.iterdir() if p.is_file() and p.suffix == ".mp3"]
    total = sum(p.stat().st_size for p in files if p.exists())
    if total <= max_bytes:
        return
    for path in sorted(files, key=lambda p: p.stat().st_mtime):
        try:
            size = path.stat().st_size
            path.unlink()
            total -= size
        except OSError:
            continue
        if total <= max_bytes:
            break


def ensure(config, *, uid: str, path: str, fmt: str | None = None) -> Path:
    """Return a complete, seekable MP3 for a non-direct source file."""
    source = Path(path)
    key = _key(source, uid, config.bitrate)
    target = cache_dir(config) / key
    if target.is_file() and target.stat().st_size > 0:
        return target
    with _lock(key):
        if target.is_file() and target.stat().st_size > 0:
            return target
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source), "-vn", "-map_metadata", "-1",
            "-c:a", "libmp3lame", "-b:a", config.bitrate,
            "-ar", "44100", "-ac", "2", "-f", "mp3", str(tmp),
        ]
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=300, check=False,
            )
            if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                error = (proc.stderr or b"")[-800:].decode("utf-8", "replace")
                raise RuntimeError(error or f"ffmpeg exit {proc.returncode}")
            os.replace(tmp, target)
            prune(config)
            logger.info("transcode_cached uid=%s bytes=%s", uid, target.stat().st_size)
            return target
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise


def warm_async(config, *, uid: str, path: str, fmt: str | None = None) -> None:
    """Prefetch the next queue track without blocking the current response."""
    if fmt in {"MP3", "M4A", "AAC", "OGG", "OPUS"}:
        return
    def work():
        try:
            ensure(config, uid=uid, path=path, fmt=fmt)
        except Exception:
            logger.exception("transcode_prefetch_failed uid=%s", uid)
    _executor.submit(work)
