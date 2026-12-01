"""Bounded free web research for artist and lyric evidence.

Sources:
- MusicBrainz (artist identity, genres/tags, artist relationships)
- LRCLIB (recording-matched lyrics, instrumental flags)
- lyrics.ovh (fallback lyrics when no version-sensitive match is available)

No paid API is used. Every response is cached in SQLite, including unsuccessful
lookups, so a missing artist/track is not researched repeatedly. Requests are
serialized behind a per-source minimum interval and a daily budget. Playback
never calls this module.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .db import now_iso
from .genres import detect_families, detect_moods, family_label, normalize_text
from .safety import contains_prohibited

logger = logging.getLogger("djt.research")

ENRICH_VERSION = 1
MB_BASE = "https://musicbrainz.org/ws/2"
LRCLIB_BASE = "https://lrclib.net/api"
LYRICS_OVH_BASE = "https://api.lyrics.ovh/v1"
MIN_LYRICS_CHARS = 120
MIN_LYRICS_MATCH = 0.85

_CLEAN_WORDS = re.compile(r"\b(clean|cleaned|edited|radio edit|censored|family friendly)\b", re.I)
_EXPLICIT_WORDS = re.compile(r"\b(explicit|dirty|uncensored)\b", re.I)


class ResearchError(RuntimeError):
    pass


class ResearchBudgetError(ResearchError):
    pass


class ProviderTransientError(ResearchError):
    """A retryable provider failure, with no negative-result cache semantics."""

    def __init__(self, source: str, message: str, *, status_code: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.source = source
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass
class ResearchContext:
    conn: object
    config: object
    gate: "Gate"


class Gate:
    """Serialized per-source spacing plus bounded provider backoff."""

    def __init__(self, config):
        self.config = config
        self._last: dict[str, float] = {}
        self._next_allowed: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._last_error: dict[str, str] = {}
        self._lock = threading.Lock()

    def wait(self, source: str) -> None:
        if source == "musicbrainz":
            interval = float(getattr(self.config, "enrich_min_interval_mb", 1.1))
        elif source == "lrclib":
            interval = float(getattr(self.config, "enrich_min_interval_lyrics", 0.7))
        else:
            interval = 1.0
        with self._lock:
            last = self._last.get(source, 0.0)
            delay = interval - (time.monotonic() - last)
            if delay > 0:
                time.sleep(delay)
            self._last[source] = time.monotonic()

    def waiting_seconds(self, source: str) -> float:
        with self._lock:
            return max(0.0, self._next_allowed.get(source, 0.0) - time.monotonic())

    def retry_after_iso(self, source: str) -> str:
        wait = self.waiting_seconds(source)
        return (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat(timespec="seconds")

    def note_success(self, source: str, *, reset_failures: bool = True) -> None:
        with self._lock:
            if reset_failures:
                self._failures.pop(source, None)
            self._next_allowed.pop(source, None)
            self._last_error.pop(source, None)

    def note_failure(self, source: str, *, retry_after: float | None = None,
                     error: str | None = None) -> float:
        with self._lock:
            attempt = int(self._failures.get(source, 0)) + 1
            self._failures[source] = attempt
            # Honor Retry-After when present; otherwise grow exponentially and
            # cap at 15 minutes. Add jitter so retries do not synchronize.
            exponential = min(900.0, float(2 ** min(attempt, 9)))
            base = max(float(retry_after or 0), exponential)
            base = min(900.0, base)
            delay = min(900.0, base * random.uniform(0.8, 1.2))
            self._next_allowed[source] = time.monotonic() + delay
            if error:
                self._last_error[source] = error[:300]
            return delay

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            return {
                "backoff": {
                    source: {
                        "attempts": int(self._failures.get(source, 0)),
                        "remaining_seconds": round(max(0.0, when - now), 1),
                        "last_error": self._last_error.get(source),
                    }
                    for source, when in self._next_allowed.items()
                    if when > now
                }
            }


def _retry_iso(days: int = 0, hours: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def stat_inc(conn, key: str, amount: int = 1) -> None:
    conn.execute(
        "INSERT INTO research_stats(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
        (key, int(amount)),
    )


def stat_get(conn, key: str) -> int:
    row = conn.execute("SELECT value FROM research_stats WHERE key=?", (key,)).fetchone()
    return int(row["value"]) if row else 0


def _cache_key(source: str, *parts) -> str:
    raw = "|".join("" if part is None else str(part) for part in parts)
    return f"{source}:v{ENRICH_VERSION}:{hashlib.sha1(raw.encode('utf-8')).hexdigest()}"


def cache_get(ctx: ResearchContext, key: str) -> dict | None:
    row = ctx.conn.execute("SELECT * FROM research_cache WHERE cache_key=?", (key,)).fetchone()
    if row is None:
        stat_inc(ctx.conn, "cache_misses")
        return None
    retry_after = row["retry_after"]
    if retry_after and retry_after > now_iso():
        stat_inc(ctx.conn, "cache_hits")
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            payload = {}
        payload["_cache"] = {
            "status": row["status"],
            "source": row["source"],
            "fetched_at": row["fetched_at"],
            "retry_after": retry_after,
        }
        return payload
    stat_inc(ctx.conn, "cache_misses")
    return None


def cache_set(ctx: ResearchContext, key: str, source: str, status: str,
              payload: dict, retry_days: int = 0, retry_hours: int = 0,
              error: str | None = None) -> None:
    ctx.conn.execute(
        """INSERT INTO research_cache(cache_key, source, status, payload_json,
                                      fetched_at, retry_after, attempts, last_error)
           VALUES(?,?,?,?,?,?,1,?)
           ON CONFLICT(cache_key) DO UPDATE SET
             status=excluded.status, payload_json=excluded.payload_json,
             fetched_at=excluded.fetched_at, retry_after=excluded.retry_after,
             attempts=research_cache.attempts+1, last_error=excluded.last_error""",
        (key, source, status, json.dumps(payload, ensure_ascii=False),
         now_iso(), _retry_iso(days=retry_days, hours=retry_hours), error),
    )


def _budget_ok(ctx: ResearchContext) -> bool:
    limit = int(getattr(ctx.config, "enrich_daily_requests", 300))
    today = datetime.now(timezone.utc).date().isoformat()
    return stat_get(ctx.conn, f"requests:{today}") < limit


def _get_json(ctx: ResearchContext, url: str, source: str) -> dict | list:
    if not _budget_ok(ctx):
        raise ResearchBudgetError("daily research request budget exhausted")
    wait = ctx.gate.waiting_seconds(source)
    if wait > 0:
        raise ProviderTransientError(
            source,
            f"{source} retry scheduled in {wait:.1f}s",
            retry_after=wait,
        )
    ctx.gate.wait(source)
    today = datetime.now(timezone.utc).date().isoformat()
    stat_inc(ctx.conn, "external_requests")
    stat_inc(ctx.conn, f"requests:{today}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": str(
                getattr(ctx.config, "enrich_contact", "") or "DJ-T/self-hosted"
            ),
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(getattr(ctx.config, "enrich_timeout", 10.0))) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            ctx.gate.note_success(source, reset_failures=False)
            stat_inc(ctx.conn, f"source_ok:{source}")
            return data
    except urllib.error.HTTPError as exc:
        stat_inc(ctx.conn, "external_errors")
        stat_inc(ctx.conn, f"source_error:{source}")
        retry_after = _retry_after_seconds(exc.headers.get("Retry-After"))
        if exc.code == 429 or exc.code >= 500:
            delay = ctx.gate.note_failure(
                source, retry_after=retry_after,
                error=f"{source} HTTP {exc.code}",
            )
            raise ProviderTransientError(
                source, f"{source} HTTP {exc.code}",
                status_code=exc.code, retry_after=delay,
            ) from exc
        raise ResearchError(f"{source} HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        stat_inc(ctx.conn, "external_errors")
        stat_inc(ctx.conn, f"source_error:{source}")
        delay = ctx.gate.note_failure(
            source, error=f"{source}: {type(exc).__name__}",
        )
        raise ProviderTransientError(
            source, f"{source}: {type(exc).__name__}", retry_after=delay,
        ) from exc
    except Exception as exc:
        stat_inc(ctx.conn, "external_errors")
        stat_inc(ctx.conn, f"source_error:{source}")
        raise ResearchError(f"{source}: {type(exc).__name__}") from exc


def _version_hint(title: str | None, album: str | None, explicit_tag: int | None) -> str | None:
    text = f"{title or ''} {album or ''}"
    if _CLEAN_WORDS.search(text):
        return "clean"
    if _EXPLICIT_WORDS.search(text):
        return "explicit"
    if explicit_tag == 1:
        return "explicit"
    return None


def _norm_title(value: str | None) -> str:
    return normalize_text(value)


def _strip_synced(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", " ", text)


def _lyrics_text(candidate: dict) -> str:
    plain = candidate.get("plainLyrics") or ""
    if plain:
        return str(plain)
    return _strip_synced(candidate.get("syncedLyrics") or "")


def _artist_exact(name: str | None, candidate: str | None) -> bool:
    return bool(name and candidate and normalize_text(name) == normalize_text(candidate))


def _candidate_lyrics(candidate: dict, track: dict, version: str | None) -> tuple[float, str | None]:
    """Return (match score, rejection reason). Requires exact artist/title."""
    if not _artist_exact(track.get("artist"), candidate.get("artistName")):
        return 0.0, "artist_mismatch"
    title = _norm_title(track.get("title"))
    ctitle = _norm_title(candidate.get("trackName"))
    if not title or not ctitle or title != ctitle:
        return 0.0, "title_mismatch"
    score = 0.55
    cversion = _version_hint(candidate.get("trackName"), candidate.get("albumName"), None)
    if version and cversion and version != cversion:
        return 0.0, "version_mismatch"
    if version and cversion and version == cversion:
        score += 0.10
    duration = track.get("duration")
    cduration = candidate.get("duration")
    if duration and cduration:
        diff = abs(float(duration) - float(cduration))
        if diff <= 2.0:
            score += 0.35
        elif diff <= 5.0:
            score += 0.15
        elif diff > 12.0:
            return 0.0, "duration_mismatch"
    album = _norm_title(track.get("album"))
    calbum = _norm_title(candidate.get("albumName"))
    if album and calbum:
        if album == calbum:
            score += 0.20
        elif album in calbum or calbum in album:
            score += 0.10
    if candidate.get("instrumental"):
        score += 0.05
    return min(1.0, round(score, 3)), None


def _cache_payload_from_lyrics(result: dict) -> dict:
    # Deliberately do not persist the full lyrics. The classification, hash and
    # matched recording metadata are enough, and avoid copying lyric text into
    # the database.
    return {k: result[k] for k in (
        "status", "reason", "confidence", "source", "instrumental",
        "lyrics_hash", "lyrics_chars", "version_hint", "evidence",
    )}


def research_lyrics(
    ctx: ResearchContext, track: dict, *, force: bool = False,
    include_text: bool = False,
) -> dict:
    title = track.get("title") or ""
    artist = track.get("artist") or ""
    album = track.get("album") or ""
    duration = track.get("duration")
    version = _version_hint(title, album, track.get("explicit_tag"))
    key = _cache_key(
        "lyrics", normalize_text(artist), normalize_text(title),
        normalize_text(album), round(float(duration or 0), 1), version or "",
    )
    if not force:
        cached = cache_get(ctx, key)
        if cached is not None:
            cache_meta = cached.pop("_cache", {}) or {}
            if not cached.get("status") and cache_meta.get("status") in {"error", "not_found"}:
                if not include_text:
                    return {
                        "status": "unknown", "reason": cache_meta.get("status"),
                        "confidence": 0.0, "source": cache_meta.get("source") or "cache",
                        "instrumental": False, "lyrics_hash": None, "lyrics_chars": 0,
                        "version_hint": version, "evidence": {"cached": True},
                        "cache_hit": True,
                    }
            elif not include_text or cached.get("lyrics_text"):
                cached["cache_hit"] = True
                return cached
            # Text is being requested for persistent storage. The classification
            # cache intentionally does not retain lyric text, so continue to the
            # provider rather than returning a textless cached result.

    if not bool(getattr(ctx.config, "enrich_online", True)):
        return {
            "status": "unknown", "reason": "online_disabled", "confidence": 0.0,
            "source": "disabled", "instrumental": False, "lyrics_hash": None,
            "lyrics_chars": 0, "version_hint": version, "evidence": {},
            "cache_hit": False,
        }

    params = urllib.parse.urlencode({"artist_name": artist, "track_name": title})
    url = f"{LRCLIB_BASE}/search?{params}"
    rejected: list[str] = []
    scored: list[tuple[float, dict]] = []
    best: dict | None = None
    best_score = 0.0
    try:
        data = _get_json(ctx, url, "lrclib")
        candidates = data if isinstance(data, list) else []
        for candidate in candidates[:25]:
            score, reason = _candidate_lyrics(candidate, track, version)
            if reason:
                rejected.append(reason)
                continue
            scored.append((score, candidate))
            if score > best_score:
                best_score = score
                best = candidate
    except ResearchError as exc:
        cache_set(ctx, key, "lrclib", "error", {
            "status": "unknown", "reason": "research_error", "confidence": 0.0,
            "source": "lrclib", "instrumental": False, "lyrics_hash": None,
            "lyrics_chars": 0, "version_hint": version,
            "evidence": {"error": str(exc)},
        }, retry_hours=24, error=str(exc))
        return {
            "status": "unknown", "reason": "research_error", "confidence": 0.0,
            "source": "lrclib", "instrumental": False, "lyrics_hash": None,
            "lyrics_chars": 0, "version_hint": version,
            "evidence": {"error": str(exc)}, "cache_hit": False,
        }

    result: dict | None = None
    ambiguous = False
    if best is not None:
        best_text = normalize_text(_lyrics_text(best))
        for score, candidate in scored:
            if abs(score - best_score) > 1e-9:
                continue
            other_text = normalize_text(_lyrics_text(candidate))
            if other_text and best_text and other_text != best_text:
                ambiguous = True
                break
    if ambiguous:
        result = {
            "status": "unknown", "reason": "ambiguous_match", "confidence": 0.30,
            "source": "lrclib", "instrumental": False, "lyrics_hash": None,
            "lyrics_chars": 0, "version_hint": version,
            "evidence": {
                "rejected": rejected[:8], "url": url,
                "best_score": best_score,
                "note": "multiple equally-scored lyric candidates disagree",
            },
        }
    if result is None and best is not None and best_score >= MIN_LYRICS_MATCH:
        lyrics = _lyrics_text(best)
        instrumental = bool(best.get("instrumental"))
        if instrumental:
            result = {
                "status": "safe", "reason": "instrumental", "confidence": 0.90,
                "source": "lrclib", "instrumental": True, "lyrics_hash": None,
                "lyrics_chars": 0, "version_hint": version,
                "evidence": {
                    "matched_title": best.get("trackName"),
                    "matched_artist": best.get("artistName"),
                    "matched_album": best.get("albumName"),
                    "matched_duration": best.get("duration"),
                    "match_score": best_score,
                    "url": url,
                    "version": version,
                },
            }
        elif lyrics.strip():
            category = contains_prohibited(lyrics)
            length_ok = len(lyrics.strip()) >= MIN_LYRICS_CHARS
            cversion = _version_hint(best.get("trackName"), best.get("albumName"), None)
            # Do not treat a clean and an explicit edit as interchangeable. If
            # the version cannot be confirmed, a clean-looking result cannot
            # establish SAFE for a version-sensitive recording.
            if category:
                if version == "clean" and cversion != "clean":
                    status, reason = "unknown", "version_unconfirmed"
                else:
                    status, reason = "unsafe", category
            elif version in {"clean", "explicit"} and cversion != version:
                status, reason = "unknown", "version_unconfirmed"
            elif length_ok:
                status, reason = "safe", "lyrics_clean"
            else:
                status, reason = "unknown", "lyrics_too_short"
            confidence = 0.85 if best_score >= 0.90 else 0.72
            if not length_ok and not category:
                confidence = min(confidence, 0.45)
            if status == "unknown" and reason == "version_unconfirmed":
                confidence = 0.40
            result = {
                "status": status, "reason": reason, "confidence": confidence,
                "source": "lrclib", "instrumental": False,
                "lyrics_text": lyrics,
                "lyrics_hash": hashlib.sha1(lyrics.encode("utf-8")).hexdigest(),
                "lyrics_chars": len(lyrics),
                "version_hint": version,
                "evidence": {
                    "matched_title": best.get("trackName"),
                    "matched_artist": best.get("artistName"),
                    "matched_album": best.get("albumName"),
                    "matched_duration": best.get("duration"),
                    "match_score": best_score,
                    "url": url,
                    "version": version,
                    "candidate_version": cversion,
                    "rejected": rejected[:5],
                },
            }

    if result is None:
        # Fallback with no recording/version metadata. Only use it when the
        # source recording has no version signal at all; an unversioned result
        # cannot establish a clean or explicit edit as equivalent.
        if version is None:
            try:
                fallback_url = (
                    f"{LYRICS_OVH_BASE}/{urllib.parse.quote(artist, safe='')}/"
                    f"{urllib.parse.quote(title, safe='')}"
                )
                fb = _get_json(ctx, fallback_url, "lyrics_ovh")
                lyrics = str((fb or {}).get("lyrics") or "")
                if lyrics.strip():
                    category = contains_prohibited(lyrics)
                    length_ok = len(lyrics.strip()) >= MIN_LYRICS_CHARS
                    if category:
                        status, reason = "unsafe", category
                    elif length_ok:
                        # lyrics.ovh has no recording/version match. Clean text
                        # from this fallback is supporting information, not
                        # enough to certify a recording as safe.
                        status, reason = "unknown", "unverified_source"
                    else:
                        status, reason = "unknown", "lyrics_too_short"
                    result = {
                        "status": status, "reason": reason,
                        "confidence": 0.35 if length_ok else 0.25,
                        "source": "lyrics_ovh", "instrumental": False,
                        "lyrics_text": lyrics,
                        "lyrics_hash": hashlib.sha1(lyrics.encode("utf-8")).hexdigest(),
                        "lyrics_chars": len(lyrics),
                        "version_hint": version,
                        "evidence": {
                            "matched_title": title, "matched_artist": artist,
                            "url": fallback_url, "version": version,
                            "match_score": 0.55, "rejected": rejected[:5],
                        },
                    }
            except ResearchError:
                pass
        if result is None:
            result = {
                "status": "unknown", "reason": "no_match", "confidence": 0.0,
                "source": "lrclib" if best is None else "lrclib_rejected",
                "instrumental": False, "lyrics_hash": None, "lyrics_chars": 0,
                "version_hint": version,
                "evidence": {"rejected": rejected[:8], "url": url},
            }

    cache_days = 90 if result["status"] in {"safe", "unsafe"} else 7
    cache_set(ctx, key, result["source"], "ok", _cache_payload_from_lyrics(result),
              retry_days=cache_days)
    result["cache_hit"] = False
    return result


def _choose_mb_artist(artists: list[dict], name: str) -> dict | None:
    target = normalize_text(name)
    exact = [a for a in artists if normalize_text(a.get("name")) == target]
    if not exact:
        return None
    exact.sort(key=lambda a: (-int(a.get("score") or 0), a.get("name") or ""))
    return exact[0]


def research_artist(ctx: ResearchContext, name: str, *, force: bool = False) -> dict:
    norm = normalize_text(name)
    key = _cache_key("musicbrainz_artist", norm)
    if not force:
        cached = cache_get(ctx, key)
        if cached is not None:
            if cached.get("status") == "ok":
                cached.pop("_cache", None)
                cached["cache_hit"] = True
                return cached
            # Transient failures are not negative metadata. Ignore an old
            # cached error and let the queue retry after backoff.
            if cached.get("status") != "error":
                cached.pop("_cache", None)
                cached["cache_hit"] = True
                return cached

    if not bool(getattr(ctx.config, "enrich_online", True)):
        return {"status": "disabled", "cache_hit": False}

    query = urllib.parse.urlencode({"query": f'artist:"{name}"', "fmt": "json", "limit": 5})
    search_url = f"{MB_BASE}/artist/?{query}"
    try:
        data = _get_json(ctx, search_url, "musicbrainz")
    except ProviderTransientError as exc:
        return {
            "status": "deferred", "source": "musicbrainz",
            "error": str(exc), "retry_after": exc.retry_after,
            "cache_hit": False,
        }
    except ResearchError as exc:
        cache_set(ctx, key, "musicbrainz", "error",
                  {"status": "error", "error": str(exc)},
                  retry_hours=24, error=str(exc))
        return {"status": "error", "error": str(exc), "cache_hit": False}

    artists = (data or {}).get("artists", []) if isinstance(data, dict) else []
    chosen = _choose_mb_artist(artists, name)
    if chosen is None:
        ctx.gate.note_success("musicbrainz")
        cache_set(ctx, key, "musicbrainz", "not_found",
                  {"status": "not_found", "query_name": name, "search_url": search_url},
                  retry_days=7)
        return {"status": "not_found", "cache_hit": False}

    mbid = chosen.get("id")
    detail_url = (
        f"{MB_BASE}/artist/{urllib.parse.quote(mbid)}"
        "?inc=genres+tags+artist-rels+url-rels&fmt=json"
    )
    try:
        detail = _get_json(ctx, detail_url, "musicbrainz")
    except ProviderTransientError as exc:
        return {
            "status": "deferred", "source": "musicbrainz",
            "error": str(exc), "retry_after": exc.retry_after,
            "cache_hit": False,
        }
    except ResearchError as exc:
        cache_set(ctx, key, "musicbrainz", "error",
                  {"status": "error", "error": str(exc), "mbid": mbid},
                  retry_hours=24, error=str(exc))
        return {"status": "error", "error": str(exc), "cache_hit": False}

    genres = []
    seen = set()
    for item in list(detail.get("genres") or []) + list(detail.get("tags") or []):
        label = str(item.get("name") or "").strip()
        if not label or label.lower() in seen:
            continue
        seen.add(label.lower())
        genres.append({"name": label, "count": int(item.get("count") or 0)})
    genres.sort(key=lambda item: (-item["count"], item["name"]))
    genres = genres[:10]

    families: list[str] = []
    for item in genres:
        for family in detect_families(item["name"]):
            if family not in families:
                families.append(family)
        if len(families) >= 4:
            break
    moods = detect_moods(" ".join(item["name"] for item in genres))

    related = []
    influences = []
    for rel in detail.get("relations") or []:
        other = rel.get("artist") or {}
        other_name = other.get("name")
        if not other_name:
            continue
        item = {
            "name": other_name,
            "type": rel.get("type"),
            "mbid": other.get("id"),
            "direction": rel.get("direction"),
        }
        if rel.get("type") in {"influenced by", "influence"}:
            influences.append(item)
        else:
            related.append(item)

    # Energy is only a coarse heuristic from the artist's genre families. It is
    # stored with low confidence and never used as a hard gate.
    high = {"metal", "punk", "electronic", "hiphop", "rock"}
    low = {"jazz", "classical", "folk", "newage", "soul", "reggae"}
    if any(f in high for f in families):
        energy = 0.75
    elif any(f in low for f in families):
        energy = 0.30
    elif families:
        energy = 0.50
    else:
        energy = None

    confidence = 0.95
    if not genres:
        confidence = 0.55
    elif len(genres) < 2:
        confidence = 0.80

    payload = {
        "status": "ok",
        "artist_name": chosen.get("name") or name,
        "query_name": name,
        "mbid": mbid,
        "score": int(chosen.get("score") or 0),
        "disambiguation": chosen.get("disambiguation"),
        "genres": genres,
        "families": families,
        "moods": moods,
        "energy": energy,
        "energy_confidence": 0.30 if energy is not None else None,
        "related": related[:30],
        "influences": influences[:20],
        "confidence": confidence,
        "source": "musicbrainz",
        "evidence": {
            "search_url": search_url,
            "detail_url": detail_url,
            "matched_name": chosen.get("name"),
            "match_score": chosen.get("score"),
            "genre_count": len(genres),
            "relation_count": len(related),
        },
        "fetched_at": now_iso(),
    }
    cache_set(ctx, key, "musicbrainz", "ok", payload, retry_days=30)
    ctx.gate.note_success("musicbrainz")
    payload["cache_hit"] = False
    return payload
