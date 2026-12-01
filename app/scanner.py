"""Library scanner: metadata, artwork, incremental/resumable indexing.

Design rules:
- The music directory is opened read-only and never written.
- Files are processed in batches; metadata parsing runs in a small thread pool.
- SQLite writes happen only on the scan thread, in short transactions.
- A scan can be interrupted and re-run; upserts are idempotent.
- Missing files are marked unavailable, never deleted.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import mutagen

from . import knowledge
from .config import Config
from .db import connect, now_iso, tx
from .genres import genre_families, normalize_text
from .safety import SAFETY_VERSION, classify_track

logger = logging.getLogger("djt.scanner")

AUDIO_EXTENSIONS = {
    ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav",
    ".aiff", ".aif", ".ape", ".wma",
}
PICTURE_NAMES = (
    "cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.jpeg",
    "folder.png", "front.jpg", "front.jpeg", "front.png", "album.jpg",
    "album.jpeg", "album.png",
)
SKIP_DIRS = {".git", ".thumbnails", "@eaDir", "#recycle", "lost+found", ".Trash"}

TITLE_KEYS = ("title", "tit2", "\xa9nam")
ARTIST_KEYS = ("artist", "tpe1", "\xa9art")
ALBUM_KEYS = ("album", "talb", "\xa9alb")
ALBUM_ARTIST_KEYS = ("albumartist", "album artist", "tpe2", "aart")
DATE_KEYS = ("date", "year", "tdrc", "tyer", "\xa9day", "originaldate")
GENRE_KEYS = ("genre", "tcon", "\xa9gen")
TRACK_KEYS = ("tracknumber", "trck", "trkn")
DISC_KEYS = ("discnumber", "tpos", "disk")
EXPLICIT_KEYS = ("itunesadvisory", "rtng", "contentrating", "txxx:itunesadvisory")


def _sqlite_int(value):
    """Fit filesystem IDs into SQLite's signed 64-bit INTEGER."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number > 2**63 - 1:
        number -= 2**64
    if number < -(2**63):
        number = 0
    return number


def _clean(value):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return None
    text = str(value).strip()
    return text or None


def _tag(tags, keys):
    if tags is None:
        return None
    wanted = {k.lower() for k in keys}
    try:
        for key, value in tags.items():
            if str(key).lower() in wanted:
                return _clean(value)
    except Exception:
        return None
    return None


def _tag_multi(tags, keys):
    """Return all values for keys, preserving list tags."""
    if tags is None:
        return []
    wanted = {k.lower() for k in keys}
    out = []
    try:
        for key, value in tags.items():
            if str(key).lower() in wanted:
                if isinstance(value, (list, tuple)):
                    out.extend(value)
                else:
                    out.append(value)
    except Exception:
        return []
    return out


def _first_int(value):
    text = _clean(value)
    if text is None:
        return None
    match = re.search(r"\d+", text)
    return int(match.group(0)) if match else None


def _year(value):
    text = _clean(value)
    if text is None:
        return None
    match = re.search(r"(19|20)\d{2}", text)
    return int(match.group(0)) if match else None


def _explicit(tags) -> int | None:
    value = _clean(_tag(tags, EXPLICIT_KEYS))
    if value is None:
        return None
    lowered = value.lower()
    if lowered in {"1", "explicit", "true", "yes"}:
        return 1
    if lowered in {"0", "2", "clean", "false", "no", "none"}:
        return 0
    try:
        number = int(lowered)
    except ValueError:
        return None
    if number == 1:
        return 1
    if number in (0, 2):
        return 0
    return None


def image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return None


def _picture(audio):
    """Return (data, mime) for the first embedded picture, or (None, None)."""
    try:
        pictures = getattr(audio, "pictures", None)
        if pictures:
            pic = pictures[0]
            data = bytes(pic.data)
            return data, getattr(pic, "mime", None) or image_mime(data)
    except Exception:
        pass

    tags = getattr(audio, "tags", None)
    if tags is not None:
        try:
            if hasattr(tags, "getall"):
                frames = tags.getall("APIC")
                if frames:
                    data = bytes(frames[0].data)
                    return data, getattr(frames[0], "mime", None) or image_mime(data)
        except Exception:
            pass
        try:
            cover = tags.get("covr")
            if cover:
                item = cover[0] if isinstance(cover, (list, tuple)) else cover
                data = bytes(item)
                return data, image_mime(data)
        except Exception:
            pass
        try:
            raw = tags.get("metadata_block_picture")
            if raw:
                item = raw[0] if isinstance(raw, (list, tuple)) else raw
                from mutagen.flac import Picture

                data = base64.b64decode(item)
                pic = Picture(data)
                return bytes(pic.data), pic.mime or image_mime(pic.data)
        except Exception:
            pass
    return None, None


def _store_artwork(config: Config, data: bytes, mime: str | None):
    if not data or len(data) > 10 * 1024 * 1024:
        return None
    mime = mime or image_mime(data)
    if not mime:
        return None
    suffix = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
    }.get(mime, "bin")
    digest = hashlib.sha1(data).hexdigest()
    target = config.artwork_dir / f"{digest}.{suffix}"
    if not target.exists():
        tmp = target.with_suffix(target.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return {
        "sha1": digest,
        "path": str(target),
        "mime": mime,
        "size": len(data),
    }


def _folder_picture(folder: str):
    try:
        entries = {name.lower(): name for name in os.listdir(folder)}
    except OSError:
        return None
    for wanted in PICTURE_NAMES:
        name = entries.get(wanted)
        if not name:
            continue
        path = os.path.join(folder, name)
        try:
            if not os.path.isfile(path):
                continue
            if os.path.getsize(path) > 10 * 1024 * 1024:
                continue
            data = Path(path).read_bytes()
        except OSError:
            continue
        mime = image_mime(data)
        if mime:
            return data, mime
    return None


def _read_text_file(path: Path, max_bytes: int = 131_072) -> str | None:
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError:
        return None
    if not data:
        return None
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _strip_lrc(text: str) -> str:
    # Remove timestamps such as [00:12.34] and LRC metadata tags.
    text = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", " ", text)
    text = re.sub(r"^\s*\[[a-z]+:.*?\]\s*$", " ", text, flags=re.IGNORECASE | re.MULTILINE)
    return re.sub(r"\s+", " ", text).strip()


def _read_lyrics(audio, tags, path: str) -> str | None:
    """Sidecar .lrc first, then common embedded lyric tags.

    Deliberately skips ``lyricist`` (a person's name, not lyrics).
    """
    base = Path(path)
    for suffix in (".lrc", ".LRC", ".txt", ".TXT"):
        sidecar = base.with_suffix(suffix)
        if sidecar.is_file():
            raw = _read_text_file(sidecar)
            if raw:
                text = _strip_lrc(raw) if suffix.lower() == ".lrc" else raw.strip()
                return text[:20_000]

    if tags is None:
        return None
    try:
        if hasattr(tags, "getall"):
            frames = tags.getall("USLT")
            if frames:
                texts = [str(getattr(frame, "text", "") or "") for frame in frames]
                text = "\n".join(part for part in texts if part).strip()
                if text:
                    return text[:20_000]
    except Exception:
        pass
    try:
        for key, value in tags.items():
            lowered = str(key).lower()
            if lowered in {"lyrics", "unsyncedlyrics", "©lyr", "uslt"} or lowered.startswith("uslt:"):
                if isinstance(value, (list, tuple)):
                    text = "\n".join(str(v) for v in value)
                else:
                    text = str(value)
                text = text.strip()
                if text:
                    return text[:20_000]
    except Exception:
        pass
    return None


def _read_one(path: str, rel_path: str, stat: os.stat_result, config: Config):
    """Worker: parse one file. Never touches the database."""
    result = {
        "path": path,
        "rel_path": rel_path,
        "stat": {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "inode": _sqlite_int(stat.st_ino),
            "device": _sqlite_int(stat.st_dev),
        },
        "meta": {},
        "art": None,
        "folder_dir": None,
        "error": None,
    }
    try:
        audio = mutagen.File(path, easy=False)
        if audio is None:
            raise ValueError("unrecognized audio container")
        info = getattr(audio, "info", None)
        tags = getattr(audio, "tags", None)
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        explicit_tag = _explicit(tags)
        title = _tag(tags, TITLE_KEYS)
        artist = _tag(tags, ARTIST_KEYS)
        album = _tag(tags, ALBUM_KEYS)
        genre = _tag(tags, GENRE_KEYS)
        fam1, fam2 = genre_families(genre)
        lyrics = None
        try:
            lyrics = _read_lyrics(audio, tags, path)
        except Exception:
            logger.exception("lyrics_extraction_failed path=%s", rel_path)
        try:
            safety_status, safety_reason, lyrics_available = classify_track(
                title, artist, album, lyrics, explicit_tag
            )
        except Exception:
            logger.exception("safety_classification_failed path=%s", rel_path)
            safety_status, safety_reason, lyrics_available = (
                "unknown", "classification_error", bool(lyrics)
            )
        result["meta"] = {
            "title": title,
            "artist": artist,
            "album": album,
            "album_artist": _tag(tags, ALBUM_ARTIST_KEYS),
            "year": _year(_tag(tags, DATE_KEYS)),
            "track_no": _first_int(_tag(tags, TRACK_KEYS)),
            "disc_no": _first_int(_tag(tags, DISC_KEYS)),
            "genre": genre,
            "duration": round(float(getattr(info, "length", 0) or 0), 3),
            "sample_rate": getattr(info, "sample_rate", None),
            "channels": getattr(info, "channels", None),
            "bitrate": getattr(info, "bitrate", None),
            "format": ext.upper() if ext else "UNKNOWN",
            "explicit_tag": explicit_tag,
            "genre_family": fam1,
            "genre_family2": fam2,
            "safety_status": safety_status,
            "safety_reason": safety_reason,
            "safety_version": SAFETY_VERSION,
            "lyrics_available": 1 if lyrics_available else 0,
        }
        data, mime = _picture(audio)
        if data:
            result["art"] = _store_artwork(config, data, mime)
        else:
            result["folder_dir"] = os.path.dirname(path)
        if not result["meta"]["duration"]:
            raise ValueError("no decodable audio stream")
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:500]
    return result


def iter_audio_files(music_dir: Path, roots: Iterable[str]) -> Iterable[tuple[str, str]]:
    music_root = music_dir.resolve()
    for root in roots:
        base = (music_dir / root).resolve() if root else music_root
        if base != music_root and not str(base).startswith(str(music_root) + os.sep):
            logger.warning("scan_root_outside_music root=%s", root)
            continue
        if not base.exists():
            logger.warning("scan_root_missing root=%s", base)
            continue
        if base.is_file():
            ext = base.suffix.lower()
            if ext in AUDIO_EXTENSIONS:
                yield str(base), os.path.relpath(base, music_dir)
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                ext = os.path.splitext(name)[1].lower()
                if ext not in AUDIO_EXTENSIONS:
                    continue
                full = os.path.join(dirpath, name)
                yield full, os.path.relpath(full, music_dir)


class Scanner:
    def __init__(self, config: Config):
        self.config = config
        self._folder_cache: dict[str, int | None] = {}

    def _artwork_id(self, conn, art: dict | None, folder_dir: str | None) -> int | None:
        payload = art
        if payload is None and folder_dir is not None:
            if folder_dir in self._folder_cache:
                return self._folder_cache[folder_dir]
            pic = _folder_picture(folder_dir)
            if pic is None:
                self._folder_cache[folder_dir] = None
                return None
            payload = _store_artwork(self.config, pic[0], pic[1])
        if payload is None:
            if folder_dir is not None:
                self._folder_cache[folder_dir] = None
            return None
        conn.execute(
            "INSERT OR IGNORE INTO artworks(sha1, path, mime, size) VALUES(?,?,?,?)",
            (payload["sha1"], payload["path"], payload["mime"], payload["size"]),
        )
        row = conn.execute("SELECT id FROM artworks WHERE sha1=?", (payload["sha1"],)).fetchone()
        artwork_id = int(row["id"]) if row else None
        if folder_dir is not None:
            self._folder_cache[folder_dir] = artwork_id
        return artwork_id

    def _upsert(self, conn, result: dict) -> str:
        meta = result["meta"]
        path = result["path"]
        rel = result["rel_path"]
        uid = hashlib.sha1(rel.encode("utf-8")).hexdigest()
        st = result["stat"]
        existing = conn.execute(
            "SELECT id, uid, path, rel_path, title, artist, album, mtime_ns, size, available "
            "FROM tracks WHERE path=?", (path,)
        ).fetchone()
        renamed = False
        if existing is None and st.get("inode") is not None and st.get("device") is not None:
            # A same-filesystem rename/move preserves inode/device. Use it only
            # when the old path is actually gone so hard links remain distinct.
            candidate = conn.execute(
                "SELECT id, uid, path, rel_path, title, artist, album, mtime_ns, size, available "
                "FROM tracks WHERE device=? AND inode=? AND path<>? "
                "ORDER BY available DESC, id LIMIT 1",
                (st.get("device"), st.get("inode"), path),
            ).fetchone()
            if candidate is not None and not Path(candidate["path"]).exists():
                existing = candidate
                renamed = True
        folder_dir = result.get("folder_dir") if result.get("art") is None else None
        art_id = self._artwork_id(conn, result.get("art"), folder_dir)
        params = {
            "uid": (existing["uid"] if existing else uid),
            "path": path,
            "rel_path": rel,
            "title": meta.get("title"),
            "artist": meta.get("artist"),
            "album": meta.get("album"),
            "album_artist": meta.get("album_artist"),
            "year": meta.get("year"),
            "track_no": meta.get("track_no"),
            "disc_no": meta.get("disc_no"),
            "genre": meta.get("genre"),
            "duration": meta.get("duration"),
            "sample_rate": meta.get("sample_rate"),
            "channels": meta.get("channels"),
            "bitrate": meta.get("bitrate"),
            "format": meta.get("format"),
            "size": st["size"],
            "mtime_ns": st["mtime_ns"],
            "inode": st["inode"],
            "device": st["device"],
            "artwork_id": art_id,
            "explicit_tag": meta.get("explicit_tag"),
            "base_genre_family": meta.get("genre_family"),
            "base_genre_family2": meta.get("genre_family2"),
            "genre_family": meta.get("genre_family"),
            "genre_family2": meta.get("genre_family2"),
            "base_safety_status": meta.get("safety_status"),
            "base_safety_reason": meta.get("safety_reason"),
            "safety_status": meta.get("safety_status"),
            "safety_reason": meta.get("safety_reason"),
            "safety_source": (
                "local_lyrics" if meta.get("safety_status") == "safe"
                else "local_lyrics_or_metadata" if (
                    meta.get("safety_status") == "unsafe" and meta.get("lyrics_available")
                )
                else "local_metadata" if meta.get("safety_status") == "unsafe"
                else "none"
            ),
            "safety_confidence": (
                0.75 if meta.get("safety_status") == "safe"
                else 0.90 if meta.get("safety_status") == "unsafe"
                else 0.0
            ),
            "safety_checked_at": now_iso(),
            "safety_version": meta.get("safety_version") or SAFETY_VERSION,
            "lyrics_available": meta.get("lyrics_available") or 0,
            "now": now_iso(),
            "id": (int(existing["id"]) if existing else None),
        }
        if existing:
            conn.execute(
                """
                UPDATE tracks SET uid=:uid, path=:path, rel_path=:rel_path, title=:title, artist=:artist,
                    album=:album, album_artist=:album_artist, year=:year, track_no=:track_no,
                    disc_no=:disc_no, genre=:genre, duration=:duration, sample_rate=:sample_rate,
                    channels=:channels, bitrate=:bitrate, format=:format, size=:size,
                    mtime_ns=:mtime_ns, inode=:inode, device=:device, artwork_id=:artwork_id,
                    explicit_tag=:explicit_tag,
                    base_genre_family=:base_genre_family,
                    base_genre_family2=:base_genre_family2,
                    genre_family=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.genre_family ELSE :genre_family END,
                    genre_family2=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.genre_family2 ELSE :genre_family2 END,
                    subgenre=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.subgenre ELSE NULL END,
                    moods_json=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.moods_json ELSE '[]' END,
                    energy=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.energy ELSE NULL END,
                    enrichment_source=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.enrichment_source ELSE NULL END,
                    enrichment_confidence=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.enrichment_confidence ELSE NULL END,
                    enrichment_updated_at=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.family IS NOT NULL AND te.confidence >= 0.5
                    ) THEN tracks.enrichment_updated_at ELSE NULL END,
                    base_safety_status=:base_safety_status,
                    base_safety_reason=:base_safety_reason,
                    safety_status=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_status ELSE :safety_status END,
                    safety_reason=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_reason ELSE :safety_reason END,
                    safety_source=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_source ELSE :safety_source END,
                    safety_confidence=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_confidence ELSE :safety_confidence END,
                    safety_checked_at=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_checked_at ELSE :safety_checked_at END,
                    safety_version=CASE WHEN EXISTS (
                        SELECT 1 FROM track_enrichment te
                        WHERE te.track_id=tracks.id
                          AND te.status IN ('enriched','reviewed')
                          AND te.safety_status IS NOT NULL
                          AND (te.manual_override=1 OR te.safety_confidence >= 0.6)
                    ) THEN tracks.safety_version ELSE :safety_version END,
                    lyrics_available=:lyrics_available,
                    available=1, missing_since=NULL, updated_at=:now
                WHERE id=:id
                """,
                params,
            )
            identity_changed = (
                normalize_text(existing["artist"]) != normalize_text(params["artist"])
                or normalize_text(existing["title"]) != normalize_text(params["title"])
            )
            if (int(existing["mtime_ns"] or 0) != int(st["mtime_ns"] or 0)
                    or int(existing["size"] or 0) != int(st["size"] or 0)):
                conn.execute(
                    "UPDATE track_enrichment SET status='stale', updated_at=? "
                    "WHERE track_id=? AND manual_override=0",
                    (params["now"], int(existing["id"])),
                )
            if identity_changed and not renamed:
                knowledge.invalidate_track_evidence(conn, int(existing["id"]))
            return "renamed" if renamed else "updated"
        conn.execute(
            """
            INSERT INTO tracks(uid, path, rel_path, title, artist, album, album_artist, year,
                track_no, disc_no, genre, duration, sample_rate, channels, bitrate, format,
                size, mtime_ns, inode, device, artwork_id, explicit_tag,
                base_genre_family, base_genre_family2, genre_family, genre_family2,
                base_safety_status, base_safety_reason, safety_status, safety_reason,
                safety_source, safety_confidence, safety_checked_at, safety_version,
                lyrics_available, available, added_at, updated_at)
            VALUES(:uid, :path, :rel_path, :title, :artist, :album, :album_artist, :year,
                :track_no, :disc_no, :genre, :duration, :sample_rate, :channels, :bitrate,
                :format, :size, :mtime_ns, :inode, :device, :artwork_id, :explicit_tag,
                :base_genre_family, :base_genre_family2, :genre_family, :genre_family2,
                :base_safety_status, :base_safety_reason, :safety_status, :safety_reason,
                :safety_source, :safety_confidence, :safety_checked_at, :safety_version,
                :lyrics_available, 1, :now, :now)
            """,
            params,
        )
        return "added"

    def scan(
        self,
        *,
        full: bool = False,
        roots: Iterable[str] | None = None,
        progress=None,
    ) -> dict:
        cfg = self.config
        if not cfg.music_dir.exists():
            raise RuntimeError(f"music directory missing: {cfg.music_dir}")
        scan_roots = tuple(roots) if roots is not None else (cfg.scan_roots or ("",))
        scan_roots = tuple(r.strip("/") for r in scan_roots if r.strip("/") or r == "")
        if not scan_roots:
            scan_roots = ("",)

        conn = connect(cfg.db_path)
        run_id = None
        started = now_iso()
        seen: set[str] = set()
        added = updated = renamed = unchanged = errors = 0
        error_rows: list[tuple[str, str]] = []

        try:
            cur = conn.execute(
                "INSERT INTO scan_runs(mode, roots, status, started_at) VALUES(?,?,?,?)",
                ("full" if full else "incremental", json.dumps(list(scan_roots)), "running", started),
            )
            run_id = int(cur.lastrowid)

            def flush(results: list[dict]):
                nonlocal added, updated, renamed, errors
                if not results:
                    return
                with tx(conn):
                    for result in results:
                        if result.get("error"):
                            errors += 1
                            error_rows.append((result["rel_path"], result["error"]))
                            continue
                        outcome = self._upsert(conn, result)
                        if outcome == "added":
                            added += 1
                        elif outcome == "renamed":
                            renamed += 1
                            updated += 1
                        else:
                            updated += 1

            def flush_done(done):
                nonlocal errors
                results = []
                for future in done:
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        errors += 1
                        error_rows.append(("<worker>", f"{type(exc).__name__}: {exc}"[:500]))
                flush(results)

            def save_progress():
                if progress:
                    progress(
                        {
                            "run_id": run_id,
                            "seen": len(seen),
                            "added": added,
                            "updated": updated,
                            "renamed": renamed,
                            "unchanged": unchanged,
                            "errors": errors,
                        }
                    )
                conn.execute(
                    "UPDATE scan_runs SET seen=?, added=?, updated=?, unchanged=?, errors=? WHERE id=?",
                    (len(seen), added, updated, unchanged, errors, run_id),
                )

            with ThreadPoolExecutor(max_workers=cfg.scan_workers) as pool:
                # A rolling window avoids a single slow file stalling a whole
                # batch. Completed files are batched before one short commit so
                # a live player is not competing with a write per file.
                pending: set[Future] = set()
                completed: list[Future] = []
                window = max(16, cfg.scan_workers * 8)

                def drain_completed(force: bool = False):
                    nonlocal completed
                    if not completed:
                        return
                    if force or len(completed) >= 16:
                        flush_done(completed)
                        completed = []
                        save_progress()

                for path, rel in iter_audio_files(cfg.music_dir, scan_roots):
                    seen.add(rel)
                    try:
                        st = os.stat(path)
                    except OSError as exc:
                        errors += 1
                        error_rows.append((rel, f"stat failed: {exc}"[:500]))
                        continue
                    if not full:
                        row = conn.execute(
                            "SELECT mtime_ns, size, available FROM tracks WHERE path=?",
                            (path,),
                        ).fetchone()
                        if (
                            row
                            and row["mtime_ns"] == st.st_mtime_ns
                            and row["size"] == st.st_size
                            and row["available"] == 1
                        ):
                            unchanged += 1
                            continue
                    pending.add(pool.submit(_read_one, path, rel, st, cfg))
                    if len(pending) >= window:
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        completed.extend(done)
                        drain_completed()
                while pending or completed:
                    if pending:
                        done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                        completed.extend(done)
                    drain_completed(force=not pending)

            # Mark tracks that were not seen as unavailable, only for scanned roots.
            if scan_roots and "" not in scan_roots:
                prefixes = tuple(str((cfg.music_dir / r).resolve()) + os.sep for r in scan_roots)
            else:
                prefixes = (str(cfg.music_dir.resolve()) + os.sep,)
            missing = 0
            rows = conn.execute(
                "SELECT id, rel_path, path FROM tracks WHERE available=1"
            ).fetchall()
            missing_ids = []
            for row in rows:
                abs_path = row["path"]
                if not abs_path.startswith(prefixes):
                    continue
                if row["rel_path"] not in seen:
                    missing_ids.append(int(row["id"]))
                    if len(missing_ids) >= 500:
                        with tx(conn):
                            now = now_iso()
                            conn.executemany(
                                "UPDATE tracks SET available=0, missing_since=?, updated_at=? WHERE id=?",
                                [(now, now, i) for i in missing_ids],
                            )
                            conn.executemany(
                                "UPDATE queue_items SET status='rejected', reason='file unavailable', "
                                "ended_at=? WHERE track_id=? AND status='queued'",
                                [(now, i) for i in missing_ids],
                            )
                        missing += len(missing_ids)
                        missing_ids = []
            if missing_ids:
                with tx(conn):
                    now = now_iso()
                    conn.executemany(
                        "UPDATE tracks SET available=0, missing_since=?, updated_at=? WHERE id=?",
                        [(now, now, i) for i in missing_ids],
                    )
                    conn.executemany(
                        "UPDATE queue_items SET status='rejected', reason='file unavailable', "
                        "ended_at=? WHERE track_id=? AND status='queued'",
                        [(now, i) for i in missing_ids],
                    )
                missing += len(missing_ids)

            if error_rows:
                with tx(conn):
                    conn.executemany(
                        "INSERT INTO scan_errors(run_id, path, error, created_at) VALUES(?,?,?,?)",
                        [(run_id, p, e, now_iso()) for p, e in error_rows[:1000]],
                    )

            finished = now_iso()
            summary = {
                "run_id": run_id,
                "mode": "full" if full else "incremental",
                "roots": list(scan_roots),
                "seen": len(seen),
                "added": added,
                "updated": updated,
                "renamed": renamed,
                "unchanged": unchanged,
                "missing": missing,
                "errors": errors,
                "started_at": started,
                "finished_at": finished,
            }
            conn.execute(
                """UPDATE scan_runs SET status='completed', finished_at=?, seen=?, added=?,
                   updated=?, unchanged=?, missing=?, errors=?, message=? WHERE id=?""",
                (
                    finished, len(seen), added, updated, unchanged, missing, errors,
                    json.dumps({"roots": list(scan_roots), "renamed": renamed}), run_id,
                ),
            )
            logger.info(
                "scan_completed run=%s mode=%s seen=%s added=%s renamed=%s updated=%s unchanged=%s missing=%s errors=%s",
                run_id, summary["mode"], len(seen), added, renamed, updated, unchanged, missing, errors,
            )
            return summary
        except BaseException as exc:
            if run_id is not None:
                try:
                    conn.execute(
                        "UPDATE scan_runs SET status='failed', finished_at=?, message=? WHERE id=?",
                        (now_iso(), f"{type(exc).__name__}: {exc}"[:500], run_id),
                    )
                except Exception:
                    pass
            logger.exception("scan_failed run=%s", run_id)
            raise
        finally:
            conn.close()


def latest_scan(conn) -> dict | None:
    row = conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def recover_interrupted_scans(db_path) -> int:
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE scan_runs SET status='interrupted', finished_at=? WHERE status='running'",
            (now_iso(),),
        )
        return cur.rowcount or 0
    finally:
        conn.close()


class ScanManager:
    """Run at most one scan at a time in the background."""

    def __init__(self, config: Config):
        self.config = config
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._daily_thread: threading.Thread | None = None
        self._daily_stop = threading.Event()
        self._state: dict = {"running": False, "last_result": None, "error": None}

    def _scan_due(self) -> bool:
        interval = float(getattr(self.config, "scan_interval_hours", 0) or 0)
        if interval <= 0:
            return False
        conn = connect(self.config.db_path)
        try:
            row = latest_scan(conn)
        finally:
            conn.close()
        if row is None:
            return True
        stamp = row.get("finished_at") or row.get("started_at")
        if not stamp:
            return True
        try:
            when = datetime.fromisoformat(str(stamp))
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= when + timedelta(hours=interval)

    def start_daily(self) -> None:
        interval = float(getattr(self.config, "scan_interval_hours", 0) or 0)
        if interval <= 0:
            return
        with self._lock:
            if self._daily_thread is not None and self._daily_thread.is_alive():
                return
            self._daily_stop.clear()

            def loop():
                while not self._daily_stop.is_set():
                    try:
                        if self._scan_due() and (self._thread is None or not self._thread.is_alive()):
                            self.start(full=False)
                    except RuntimeError:
                        pass
                    except Exception:
                        logger.exception("daily_scan_schedule_failed")
                    self._daily_stop.wait(60)

            self._daily_thread = threading.Thread(
                target=loop, name="djt-scan-daily", daemon=True,
            )
            self._daily_thread.start()

    def stop_daily(self) -> None:
        self._daily_stop.set()
        thread = self._daily_thread
        if thread is not None:
            thread.join(timeout=2)

    def start(self, *, full: bool = False, roots: Iterable[str] | None = None) -> dict:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("a scan is already running")
            self._state = {"running": True, "mode": "full" if full else "incremental",
                           "started_at": now_iso(), "last_result": None, "error": None}

            def run():
                scanner = Scanner(self.config)
                try:
                    result = scanner.scan(full=full, roots=roots)
                    with self._lock:
                        self._state.update(running=False, last_result=result, finished_at=now_iso())
                except Exception as exc:
                    with self._lock:
                        self._state.update(running=False, error=f"{type(exc).__name__}: {exc}",
                                           finished_at=now_iso())

            self._thread = threading.Thread(target=run, name="djt-scan", daemon=True)
            self._thread.start()
            return dict(self._state)

    def status(self) -> dict:
        with self._lock:
            state = dict(self._state)
            daily_alive = bool(
                self._daily_thread is not None and self._daily_thread.is_alive()
            )
        conn = connect(self.config.db_path)
        try:
            state["latest_run"] = latest_scan(conn)
        finally:
            conn.close()
        interval = float(getattr(self.config, "scan_interval_hours", 0) or 0)
        latest = state.get("latest_run") or {}
        last_scan = latest.get("finished_at") or latest.get("started_at")
        next_scan = None
        if interval > 0:
            if last_scan:
                try:
                    when = datetime.fromisoformat(str(last_scan))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    next_scan = (when + timedelta(hours=interval)).isoformat(timespec="seconds")
                except ValueError:
                    next_scan = None
            else:
                next_scan = now_iso()
        state["daily"] = {
            "enabled": interval > 0,
            "interval_hours": interval,
            "thread_alive": daily_alive,
            "last_scan_at": last_scan,
            "next_scan_at": next_scan,
        }
        return state

    def wait(self, timeout: float | None = None):
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
