"""Server-owned continuous playout.

One thread and one ffmpeg child per active session. The HTTP response is an
endless MP3 stream; track boundaries happen inside this loop, never in the
browser. Skip/station changes alter what this loop writes into the same stream.

Resource rules:
- 8 KiB chunks, a 16-chunk (128 KiB) queue, and a 2-second token-bucket lead.
- ffmpeg reads the file, decodes it, and encodes MP3 to a pipe.
- A slow client blocks the queue, which blocks the pipe; no unbounded buffering.
"""
from __future__ import annotations

import collections
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass

from .config import Config
from .db import connect
from .sessions import claim_next, complete

logger = logging.getLogger("djt.playout")


def _bitrate_bps(value: str) -> int:
    text = (value or "192k").strip().lower()
    try:
        if text.endswith("k"):
            return int(float(text[:-1]) * 1000)
        if text.endswith("m"):
            return int(float(text[:-1]) * 1_000_000)
        return int(float(text))
    except ValueError:
        return 192_000


class Pacer:
    """Token bucket: allows a small initial burst, then real-time pace."""

    def __init__(self, bytes_per_second: int, lead_seconds: float):
        self.bps = max(1, int(bytes_per_second))
        self.capacity = max(self.bps, int(self.bps * max(0.0, lead_seconds)))
        self.tokens = float(self.capacity)
        self.last = time.monotonic()

    def wait(self, nbytes: int, stop: threading.Event) -> bool:
        while not stop.is_set():
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.bps)
            self.last = now
            need = min(nbytes, self.capacity)
            if self.tokens >= need:
                self.tokens -= need
                return True
            delay = (need - self.tokens) / self.bps
            time.sleep(max(0.005, min(delay, 0.5)))
        return False


@dataclass
class PlayerStats:
    tracks_played: int = 0
    tracks_skipped: int = 0
    tracks_rejected: int = 0
    bytes_sent: int = 0
    last_error: str | None = None


class SessionPlayer:
    def __init__(self, config: Config, session_id: int):
        self.config = config
        self.session_id = session_id
        self.chunk_bytes = config.chunk_bytes
        self.chunks: queue.Queue[bytes] = queue.Queue(maxsize=config.queue_chunks)
        self.stop_event = threading.Event()
        self._skip_lock = threading.Lock()
        self._skip_epoch = 0
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._silence = self._make_silence()
        self._pacer = Pacer(_bitrate_bps(config.bitrate) // 8, config.stream_lead_seconds)
        self.stats = PlayerStats()

    # ---- lifecycle -----------------------------------------------------
    def start(self) -> None:
        with self._proc_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self.stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name=f"djt-player-{self.session_id}", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._terminate_proc()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)

    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def skip(self) -> None:
        with self._skip_lock:
            self._skip_epoch += 1
        while True:
            try:
                self.chunks.get_nowait()
            except queue.Empty:
                break
        self._terminate_proc()

    def _terminate_proc(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass

    # ---- output --------------------------------------------------------
    def get(self, timeout: float = 0.5) -> bytes | None:
        try:
            return self.chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def _put(self, chunk: bytes) -> bool:
        while not self.stop_event.is_set():
            try:
                self.chunks.put(chunk, timeout=0.25)
                self.stats.bytes_sent += len(chunk)
                return True
            except queue.Full:
                continue
        return False

    def _make_silence(self) -> bytes:
        try:
            result = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-t", "1", "-c:a", "libmp3lame", "-b:a", self.config.bitrate,
                    "-ar", "44100", "-ac", "2", "-f", "mp3", "pipe:1",
                ],
                capture_output=True,
                timeout=10,
                check=False,
            )
            return result.stdout if result.returncode == 0 else b""
        except Exception:
            logger.exception("silence_generation_failed")
            return b""

    # ---- playout -------------------------------------------------------
    def _run(self) -> None:
        conn = connect(self.config.db_path)
        failures = 0
        logger.info("player_started session=%s", self.session_id)
        try:
            while not self.stop_event.is_set():
                item = claim_next(conn, self.session_id)
                if item is None:
                    if not self._idle_once(conn):
                        break
                    continue
                path = item.get("path")
                if not path or not os.path.isfile(path):
                    self._reject(item["item_id"], "file missing")
                    failures += 1
                    time.sleep(min(2.0, 0.2 * failures))
                    continue
                epoch = self._current_epoch()
                played = self._play_item(conn, item, epoch)
                if played:
                    failures = 0
                else:
                    failures += 1
                    time.sleep(min(2.0, 0.3 * failures))
        except Exception:
            logger.exception("player_crashed session=%s", self.session_id)
        finally:
            self._terminate_proc()
            conn.close()
            logger.info("player_stopped session=%s", self.session_id)

    def _current_epoch(self) -> int:
        with self._skip_lock:
            return self._skip_epoch

    def _idle_once(self, conn) -> bool:
        """Check for a track; otherwise write ~1 s of silence to keep the stream open."""
        if self.stop_event.is_set():
            return False
        item = claim_next(conn, self.session_id)
        if item is not None:
            try:
                self._play_claimed(conn, item)
            finally:
                time.sleep(0.05)
            return not self.stop_event.is_set()
        if self._silence:
            for offset in range(0, len(self._silence), self.chunk_bytes):
                piece = self._silence[offset:offset + self.chunk_bytes]
                if not self._pacer.wait(len(piece), self.stop_event):
                    return False
                if not self._put(piece):
                    return False
        else:
            time.sleep(0.5)
        return not self.stop_event.is_set()

    def _play_claimed(self, conn, item) -> bool:
        path = item.get("path")
        if not path or not os.path.isfile(path):
            self._reject(item["item_id"], "file missing")
            return False
        return self._play_item(conn, item, self._current_epoch())

    def _play_item(self, conn, item, epoch: int) -> bool:
        item_id = int(item["item_id"])
        if self._current_epoch() != epoch:
            return False
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", item["path"], "-vn", "-map_metadata", "-1",
            "-c:a", "libmp3lame", "-b:a", self.config.bitrate,
            "-ar", "44100", "-ac", "2", "-f", "mp3", "pipe:1",
        ]
        logger.info(
            "track_start session=%s item=%s uid=%s title=%s artist=%s",
            self.session_id, item_id, item.get("uid"), item.get("title"), item.get("artist"),
        )
        stderr_tail: collections.deque[str] = collections.deque(maxlen=20)

        def drain():
            try:
                for raw in iter(proc.stderr.readline, b""):
                    stderr_tail.append(raw.decode("utf-8", "replace").rstrip())
            except Exception:
                pass

        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            )
        except Exception as exc:
            self._reject(item_id, f"ffmpeg start failed: {exc}")
            return False
        with self._proc_lock:
            self._proc = proc
        stderr_thread = threading.Thread(target=drain, daemon=True)
        stderr_thread.start()
        wrote = 0
        skipped = False
        try:
            assert proc.stdout is not None
            while not self.stop_event.is_set():
                if self._current_epoch() != epoch:
                    skipped = True
                    break
                try:
                    chunk = proc.stdout.read(self.chunk_bytes)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                if not self._pacer.wait(len(chunk), self.stop_event):
                    break
                if not self._put(chunk):
                    break
                wrote += len(chunk)
        finally:
            if self._current_epoch() != epoch:
                skipped = True
            if skipped or self.stop_event.is_set():
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
            stderr_thread.join(timeout=1)
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None

        if skipped:
            self.stats.tracks_skipped += 1
            logger.info("track_skipped session=%s item=%s", self.session_id, item_id)
            return True
        if self.stop_event.is_set():
            return False
        if rc != 0 or wrote == 0:
            error = "; ".join(stderr_tail)[-800:] or f"ffmpeg exit {rc}"
            self._reject(item_id, error)
            self.stats.last_error = error
            logger.warning(
                "track_rejected session=%s item=%s uid=%s rc=%s error=%s",
                self.session_id, item_id, item.get("uid"), rc, error,
            )
            return False
        complete(conn, self.session_id, item_id, "played")
        self.stats.tracks_played += 1
        logger.info("track_finished session=%s item=%s bytes=%s", self.session_id, item_id, wrote)
        return True

    def _reject(self, item_id: int, reason: str) -> None:
        self.stats.tracks_rejected += 1
        try:
            conn = connect(self.config.db_path)
            try:
                complete(conn, self.session_id, item_id, "rejected", reason[:500])
            finally:
                conn.close()
        except Exception:
            logger.exception("reject_failed session=%s item=%s", self.session_id, item_id)


class PlayerRegistry:
    def __init__(self, config: Config):
        self.config = config
        self._players: dict[int, SessionPlayer] = {}
        self._lock = threading.Lock()

    def attach(self, session_id: int) -> SessionPlayer:
        """Attach a new stream response, replacing any previous one."""
        with self._lock:
            old = self._players.get(session_id)
            if old is not None:
                old.stop()
            player = SessionPlayer(self.config, session_id)
            self._players[session_id] = player
            player.start()
            return player

    def detach(self, session_id: int, player: SessionPlayer) -> None:
        with self._lock:
            if self._players.get(session_id) is player:
                self._players.pop(session_id, None)
        player.stop()

    def get(self, session_id: int) -> SessionPlayer | None:
        with self._lock:
            return self._players.get(session_id)

    def skip(self, session_id: int) -> bool:
        player = self.get(session_id)
        if player is not None:
            player.skip()
            return True
        return False

    def stop(self, session_id: int) -> None:
        with self._lock:
            player = self._players.pop(session_id, None)
        if player is not None:
            player.stop()

    def stop_all(self) -> None:
        with self._lock:
            players = list(self._players.values())
            self._players.clear()
        for player in players:
            player.stop()
