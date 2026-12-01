"""One-time metadata enrichment for rows created before M2.

The M1 catalog has no genre-family or safety columns. A short startup pass fills
them from the metadata already in SQLite so stations are usable immediately.
A later full scan (or the first scan after this deploy) additionally extracts
lyrics and can refine the safety state.
"""
from __future__ import annotations

import logging

from .db import connect, tx
from .genres import genre_families
from .safety import SAFETY_VERSION, classify_track

logger = logging.getLogger("djt.enrich")


def backfill_metadata(db_path, *, batch_size: int = 500) -> dict:
    conn = connect(db_path)
    counts = {"genre": 0, "safety": 0}
    try:
        last_id = 0
        while True:
            rows = conn.execute(
                """SELECT id, title, artist, album, genre, explicit_tag,
                          genre_family, safety_status, safety_version, lyrics_available
                   FROM tracks
                   WHERE id > ? AND (genre_family IS NULL OR safety_status IS NULL)
                   ORDER BY id LIMIT ?""",
                (last_id, batch_size),
            ).fetchall()
            if not rows:
                break
            updates = []
            for row in rows:
                last_id = int(row["id"])
                fam1, fam2 = genre_families(row["genre"])
                if row["safety_status"] is None:
                    status, reason, lyrics_available = classify_track(
                        row["title"], row["artist"], row["album"], None,
                        row["explicit_tag"],
                    )
                    counts["safety"] += 1
                else:
                    status = row["safety_status"]
                    reason = None
                    lyrics_available = int(row["lyrics_available"] or 0)
                updates.append((
                    fam1, fam2, status, reason, SAFETY_VERSION,
                    lyrics_available, int(row["id"]),
                ))
                counts["genre"] += 1
            with tx(conn):
                conn.executemany(
                    """UPDATE tracks SET genre_family=?, genre_family2=?,
                              safety_status=?, safety_reason=?, safety_version=?,
                              lyrics_available=?
                       WHERE id=?""",
                    updates,
                )
        if counts["genre"] or counts["safety"]:
            logger.info(
                "backfill_metadata genres=%s safety=%s",
                counts["genre"], counts["safety"],
            )
        return counts
    finally:
        conn.close()
