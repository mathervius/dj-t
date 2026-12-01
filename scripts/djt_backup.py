#!/usr/bin/env python3
"""Backup/restore DJ-T's SQLite database with integrity checks.

Examples (inside the container):
  python scripts/djt_backup.py backup --db /data/djt.sqlite3 --out /data/backups/djt.sqlite3
  python scripts/djt_backup.py verify --db /data/backups/djt.sqlite3
  # stop the container before restoring
  python scripts/djt_backup.py restore --backup /data/backups/djt.sqlite3 --db /data/djt.sqlite3 --force

The backup API is safe while the app is running (WAL-aware). Restore writes the
target database and should only be used while the app is stopped.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def backup(db: Path, out: Path) -> None:
    if not db.is_file():
        raise SystemExit(f"database not found: {db}")
    out.parent.mkdir(parents=True, exist_ok=True)
    src = _connect(db)
    dst = _connect(out)
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise SystemExit(f"backup integrity check failed: {check}")
        print(f"backup ok: {out} ({out.stat().st_size} bytes)")
    finally:
        dst.close()
        src.close()


def verify(db: Path) -> None:
    if not db.is_file():
        raise SystemExit(f"database not found: {db}")
    conn = _connect(db)
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        tracks = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
        enriched = conn.execute(
            "SELECT count(*) FROM track_enrichment"
        ).fetchone()[0] if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_enrichment'"
        ).fetchone() else 0
        print(f"integrity={check} schema={version[0] if version else '?'} "
              f"tracks={tracks} enriched_tracks={enriched}")
        if check != "ok":
            raise SystemExit(1)
    finally:
        conn.close()


def restore(backup_path: Path, db: Path, force: bool) -> None:
    if not force:
        raise SystemExit("refusing to overwrite the live database without --force; stop the container first")
    if not backup_path.is_file():
        raise SystemExit(f"backup not found: {backup_path}")
    src = _connect(backup_path)
    dst = _connect(db)
    try:
        check = src.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise SystemExit(f"backup integrity check failed: {check}")
        src.backup(dst)
        print(f"restore ok: {db}")
    finally:
        dst.close()
        src.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--db", required=True, type=Path)
    b.add_argument("--out", required=True, type=Path)
    v = sub.add_parser("verify")
    v.add_argument("--db", required=True, type=Path)
    r = sub.add_parser("restore")
    r.add_argument("--backup", required=True, type=Path)
    r.add_argument("--db", required=True, type=Path)
    r.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.command == "backup":
        backup(args.db, args.out)
    elif args.command == "verify":
        verify(args.db)
    else:
        restore(args.backup, args.db, args.force)


if __name__ == "__main__":
    main()
