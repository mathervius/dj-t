#!/usr/bin/env python3
"""Capture and compare stable DJ-T migration evidence.

Examples (run against copies, never the live database):
  python scripts/djt_migration_check.py capture --db /data/djt.sqlite3 --out /data/migration-before.json
  python scripts/djt_migration_check.py compare --before /data/migration-before.json \
      --after /data/migration-after.json

The capture includes record counts, stable primary/identity keys, selected row
fingerprints, schema version, integrity check, and cache file inventory. It does
not copy secrets or dump full user content to stdout.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

COUNT_TABLES = (
    "users", "auth_sessions", "sessions", "stations", "tracks", "queue_items",
    "play_history", "track_enrichment", "artist_enrichment", "track_lyrics",
    "music_evidence", "track_music_evidence", "music_hit_tracks",
    "commentary_segments", "commentary_history", "session_dj_prefs",
    "sponsor_history", "settings", "scan_runs", "research_queue",
)

# table: (key expression, selected columns to fingerprint)
STABLE = {
    "users": ("id", ("id", "username", "password_hash", "is_admin", "enabled")),
    "tracks": ("uid", (
        "id", "uid", "path", "rel_path", "title", "artist", "album",
        "album_artist", "year", "track_no", "disc_no", "genre", "duration",
        "format", "available", "genre_family", "genre_family2", "safety_status",
        "safety_version", "lyrics_available",
    )),
    "stations": ("id", (
        "id", "name", "description", "seed_type", "profile_json", "discovery",
        "work_safe",
    )),
    "sessions": ("id", ("id", "token", "name", "station_id", "created_at")),
    "queue_items": ("id", ("id", "session_id", "track_id", "segment_id", "station_id", "kind")),
    "play_history": ("id", ("id", "session_id", "track_id", "completed", "station_id")),
    "commentary_segments": ("id", (
        "id", "cache_key", "kind", "text", "audio_path", "duration",
        "content_type", "source_json", "version",
    )),
    "commentary_history": ("id", (
        "id", "session_id", "segment_id", "kind", "station_id", "hour_key",
        "status",
    )),
    "session_dj_prefs": ("session_id", (
        "session_id", "dj_enabled", "frequency", "weather_enabled", "weather_zip",
        "sponsors_enabled",
    )),
    "track_enrichment": ("track_id", (
        "track_id", "artist_key", "status", "genre", "subgenre", "family",
        "family2", "moods_json", "energy", "confidence", "recording_mbid",
        "release_mbid", "lyrics_source", "lyrics_match", "lyrics_explicit",
        "safety_status", "safety_version", "manual_override", "override_json",
    )),
    "artist_enrichment": ("artist_key", (
        "artist_key", "artist_name", "mbid", "genres_json", "families_json",
        "moods_json", "related_json", "influences_json", "status",
        "manual_override", "override_json",
    )),
    "track_lyrics": ("track_id", (
        "track_id", "status", "lyrics_hash", "manual_override",
        "safety_status", "safety_version",
    )),
    "music_evidence": ("id", (
        "id", "source", "chart", "evidence_type", "artist", "title",
        "year_start", "year_end", "peak_position", "weeks_on_chart",
        "weeks_at_no1",
    )),
    "track_music_evidence": ("track_id || ':' || evidence_id", (
        "track_id", "evidence_id", "match_method", "match_confidence", "preferred",
    )),
    "music_hit_tracks": ("track_id || ':' || evidence_id", (
        "track_id", "evidence_id", "source", "year_start", "year_end",
        "peak_position", "weeks_on_chart", "preferred",
    )),
    "settings": ("key", ("key", "value")),
    "sponsor_history": ("id", (
        "id", "session_id", "sponsor_key", "sponsor_name", "script", "event",
        "hour_key",
    )),
}


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _counts(conn) -> dict:
    result = {}
    existing = {
        row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    for table in COUNT_TABLES:
        result[table] = (
            int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            if table in existing else None
        )
    return result


def _stable(conn):
    keys = {}
    hashes = {}
    columns = {
        row["name"]: {item["name"] for item in conn.execute(f"PRAGMA table_info({row['name']})")}
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) if row["name"] in STABLE
    }
    for table, (key_expr, wanted) in STABLE.items():
        if table not in columns:
            keys[table] = None
            hashes[table] = None
            continue
        selected = [name for name in wanted if name in columns[table]]
        rows = conn.execute(
            f"SELECT {key_expr} AS _key, * FROM {table} ORDER BY _key"
        ).fetchall()
        keys[table] = [str(row["_key"]) for row in rows]
        digest = hashlib.sha256()
        for row in rows:
            values = [str(row[name]) if row[name] is not None else "" for name in selected]
            digest.update(("\x1f".join(values) + "\n").encode("utf-8"))
        hashes[table] = {"count": len(rows), "sha256": digest.hexdigest(),
                        "columns": selected}
    return {"keys": keys, "hashes": hashes}


def _file_inventory(data_dir: str) -> dict:
    base = Path(data_dir)
    result = {}
    for name in ("artwork", "commentary-cache", "transcode-cache", "backups"):
        path = base / name
        count = 0
        total = 0
        if path.is_dir():
            for item in path.rglob("*"):
                if item.is_file():
                    count += 1
                    total += item.stat().st_size
        result[name] = {"files": count, "bytes": total}
    return result


def capture(db_path: str, data_dir: str) -> dict:
    conn = _connect(db_path)
    try:
        schema = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        result = {
            "database": str(db_path),
            "data_dir": str(data_dir),
            "schema_version": schema["value"] if schema else None,
            "quick_check": conn.execute("PRAGMA quick_check").fetchone()[0],
            "counts": _counts(conn),
            **_stable(conn),
            "files": _file_inventory(data_dir),
        }
    finally:
        conn.close()
    return result


def compare(before: dict, after: dict) -> dict:
    findings = []
    expected = {"schema_version": (before.get("schema_version"), after.get("schema_version"))}
    if before.get("quick_check") != "ok" or after.get("quick_check") != "ok":
        findings.append("database quick_check is not ok")
    for table, old in (before.get("counts") or {}).items():
        new = (after.get("counts") or {}).get(table)
        if old is None or new is None:
            continue
        if new < old:
            findings.append(f"count decreased: {table} {old} -> {new}")
    for table, old_keys in (before.get("keys") or {}).items():
        new_keys = (after.get("keys") or {}).get(table)
        if old_keys is None or new_keys is None:
            continue
        old_set, new_set = set(old_keys), set(new_keys)
        missing = sorted(old_set - new_set)
        if missing:
            findings.append(f"missing stable keys: {table} count={len(missing)} sample={missing[:5]}")
    for table, old in (before.get("hashes") or {}).items():
        new = (after.get("hashes") or {}).get(table)
        if not old or not new:
            continue
        if old.get("sha256") != new.get("sha256"):
            findings.append(f"fingerprint changed: {table} {old.get('count')} -> {new.get('count')}")
    for name, old in (before.get("files") or {}).items():
        new = (after.get("files") or {}).get(name) or {}
        if int(new.get("files") or 0) < int(old.get("files") or 0):
            findings.append(f"cache file count decreased: {name}")
    return {
        "ok": not findings,
        "schema_before": expected["schema_version"][0],
        "schema_after": expected["schema_version"][1],
        "findings": findings,
        "counts_before": before.get("counts"),
        "counts_after": after.get("counts"),
        "hashes_before": {k: v.get("sha256") if v else None for k, v in (before.get("hashes") or {}).items()},
        "hashes_after": {k: v.get("sha256") if v else None for k, v in (after.get("hashes") or {}).items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--db", required=True)
    cap.add_argument("--data-dir", required=True)
    cap.add_argument("--out", required=True)
    cmp = sub.add_parser("compare")
    cmp.add_argument("--before", required=True)
    cmp.add_argument("--after", required=True)
    cmp.add_argument("--out")
    args = parser.parse_args()
    if args.command == "capture":
        data = capture(args.db, args.data_dir)
        Path(args.out).write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        print(f"captured schema={data['schema_version']} quick_check={data['quick_check']} counts={data['counts']}")
        return 0
    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))
    result = compare(before, after)
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
