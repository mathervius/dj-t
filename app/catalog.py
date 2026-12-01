"""Catalog queries. Every query is bounded by a limit and an offset."""
from __future__ import annotations

import json
import re
import sqlite3

MAX_LIMIT = 200
SORTS = {
    "title": "t.title COLLATE NOCASE, t.artist COLLATE NOCASE",
    "artist": "t.artist COLLATE NOCASE, t.album COLLATE NOCASE, t.track_no",
    "album": "t.album COLLATE NOCASE, t.track_no",
    "year": "t.year, t.artist COLLATE NOCASE",
    "added": "t.added_at DESC",
    "duration": "t.duration",
}


def clamp_limit(value: int, default: int = 50) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_LIMIT, value))


def clamp_offset(value: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(1_000_000, value))


def _fts_query(text: str) -> str | None:
    tokens = re.findall(r"[^\s\"()]+", text or "")
    tokens = [t for t in tokens if len(t) <= 64][:8]
    if not tokens:
        return None
    return " ".join('"' + t.replace('"', '""') + '"*' for t in tokens)


def _json_list(value) -> list:
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def track_payload(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    return {
        "uid": d.get("uid"),
        "title": d.get("title") or "",
        "artist": d.get("artist") or "",
        "album": d.get("album") or "",
        "album_artist": d.get("album_artist") or "",
        "genre": d.get("genre") or "",
        "year": d.get("year"),
        "duration": d.get("duration"),
        "track_no": d.get("track_no"),
        "disc_no": d.get("disc_no"),
        "format": d.get("format") or "",
        "bitrate": d.get("bitrate"),
        "sample_rate": d.get("sample_rate"),
        "channels": d.get("channels"),
        "artwork_id": d.get("artwork_id"),
        "explicit": d.get("explicit_tag"),
        "genre_family": d.get("genre_family"),
        "genre_family2": d.get("genre_family2"),
        "base_genre_family": d.get("base_genre_family"),
        "subgenre": d.get("subgenre"),
        "moods": _json_list(d.get("moods_json")),
        "energy": d.get("energy"),
        "enrichment_source": d.get("enrichment_source"),
        "enrichment_confidence": d.get("enrichment_confidence"),
        "enriched": bool(d.get("enrichment_source")),
        "safety_status": d.get("safety_status") or "unknown",
        "safety_reason": d.get("safety_reason"),
        "safety_source": d.get("safety_source"),
        "safety_confidence": d.get("safety_confidence"),
        "lyrics_available": bool(d.get("lyrics_available")),
        "available": bool(d.get("available", 1)),
        "path": d.get("path"),
    }


def _filters(artist, album, genre):
    clauses = ["t.available=1"]
    params: list = []
    if artist:
        clauses.append("t.artist = ? COLLATE NOCASE")
        params.append(artist)
    if album:
        clauses.append("t.album = ? COLLATE NOCASE")
        params.append(album)
    if genre:
        clauses.append("t.genre = ? COLLATE NOCASE")
        params.append(genre)
    return clauses, params


def search_tracks(
    conn: sqlite3.Connection,
    *,
    q: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    genre: str | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: str = "artist",
) -> dict:
    limit = clamp_limit(limit)
    offset = clamp_offset(offset)
    order = SORTS.get(sort or "artist", SORTS["artist"])
    clauses, params = _filters(artist, album, genre)
    fts = _fts_query(q) if q else None
    if fts:
        where = " AND ".join(["tracks_fts MATCH ?", *clauses])
        base = "FROM tracks t JOIN tracks_fts ON tracks_fts.rowid=t.id WHERE " + where
        values = [fts, *params]
    else:
        base = "FROM tracks t WHERE " + " AND ".join(clauses)
        values = list(params)
    total = conn.execute("SELECT count(*) " + base, values).fetchone()[0]
    rows = conn.execute(
        f"SELECT t.* {base} ORDER BY {order} LIMIT ? OFFSET ?",
        [*values, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [track_payload(row) for row in rows],
    }


def get_track(conn: sqlite3.Connection, uid: str) -> dict | None:
    row = conn.execute("SELECT * FROM tracks WHERE uid=?", (uid,)).fetchone()
    return track_payload(row) if row else None


def get_track_row(conn: sqlite3.Connection, uid: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tracks WHERE uid=?", (uid,)).fetchone()


def get_track_by_id(conn: sqlite3.Connection, track_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
    return track_payload(row) if row else None


def list_artists(conn, *, q=None, limit=100, offset=0) -> dict:
    limit = clamp_limit(limit, 100)
    offset = clamp_offset(offset)
    clause = "available=1 AND artist IS NOT NULL AND trim(artist) <> ''"
    params: list = []
    if q:
        clause += " AND artist LIKE ? COLLATE NOCASE"
        params.append(f"%{q}%")
    total = conn.execute(f"SELECT count(DISTINCT artist) FROM tracks WHERE {clause}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT artist AS name, count(*) AS tracks, count(DISTINCT album) AS albums,
                   min(artwork_id) AS artwork_id
            FROM tracks WHERE {clause}
            GROUP BY artist ORDER BY artist COLLATE NOCASE LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}


def list_albums(conn, *, artist=None, q=None, limit=100, offset=0) -> dict:
    limit = clamp_limit(limit, 100)
    offset = clamp_offset(offset)
    clause = "available=1 AND album IS NOT NULL AND trim(album) <> ''"
    params: list = []
    if artist:
        clause += " AND artist = ? COLLATE NOCASE"
        params.append(artist)
    if q:
        clause += " AND album LIKE ? COLLATE NOCASE"
        params.append(f"%{q}%")
    total = conn.execute(
        f"SELECT count(*) FROM (SELECT 1 FROM tracks WHERE {clause} GROUP BY artist, album)",
        params,
    ).fetchone()[0]
    rows = conn.execute(
        f"""SELECT artist, album AS name, min(year) AS year, count(*) AS tracks,
                   min(artwork_id) AS artwork_id
            FROM tracks WHERE {clause}
            GROUP BY artist, album
            ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}


def list_genres(conn, *, limit=200, offset=0) -> dict:
    limit = clamp_limit(limit, 200)
    offset = clamp_offset(offset)
    rows = conn.execute(
        """SELECT genre AS name, count(*) AS tracks FROM tracks
           WHERE available=1 AND genre IS NOT NULL AND trim(genre) <> ''
           GROUP BY genre ORDER BY tracks DESC, genre COLLATE NOCASE LIMIT ? OFFSET ?""",
        (limit, offset),
    ).fetchall()
    total = conn.execute(
        """SELECT count(DISTINCT genre) FROM tracks
           WHERE available=1 AND genre IS NOT NULL AND trim(genre) <> ''"""
    ).fetchone()[0]
    return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}


def stats(conn) -> dict:
    row = conn.execute(
        """SELECT count(*) AS tracks,
                  count(DISTINCT artist) AS artists,
                  count(DISTINCT album) AS albums,
                  count(DISTINCT genre) AS genres,
                  sum(CASE WHEN available=1 THEN 1 ELSE 0 END) AS available,
                  sum(CASE WHEN artwork_id IS NOT NULL THEN 1 ELSE 0 END) AS with_artwork
           FROM tracks"""
    ).fetchone()
    return dict(row)


def get_artwork(conn, artwork_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM artworks WHERE id=?", (artwork_id,)).fetchone()
