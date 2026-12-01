#!/usr/bin/env python3
"""Validate M4 musical identity against a real DJ-T catalog copy.

Usage:
    python scripts/m4_validate.py /path/to/djt.sqlite3

The script creates temporary stations and playlists. Run it on a copy, not the
live database. It prints accepted/rejected real-artist pairs with evidence and
the measured family/era/safety composition of representative stations.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import director, stations
from app.db import connect, init_db
from app.genres import mood_families, mood_identity_families


def main(db_path: str) -> int:
    init_db(db_path)
    conn = connect(db_path)
    try:
        print("== M3 vs M4 mood palette ==")
        old = set(mood_families(["upbeat"]))
        new = set(mood_identity_families(["upbeat"]))
        print("M3 upbeat families:", sorted(old))
        print("M4 upbeat families:", sorted(new))
        print("removed cross-identity families:", sorted(old - new))
        foreign = conn.execute(
            "SELECT count(*) FROM tracks WHERE available=1 AND "
            "(genre_family IN ('metal','hiphop','folk','world') OR "
            "genre_family2 IN ('metal','hiphop','folk','world'))"
        ).fetchone()[0]
        print("catalog tracks in removed families:", foreign)

        descriptions = [
            "90s alternative metal, aggressive, no rap",
            "80s rock with some deeper cuts",
            "Upbeat 70s and 80s music",
            "Music like Green Day",
            "90s hip hop",
            "chill jazz",
            "Christmas music",
        ]
        for description in descriptions:
            station = stations.create_station(conn, description=description, discovery=0)
            result = stations.playlist(conn, stations.station_row(conn, station["id"]), 50)
            families = result["summary"]["families"]
            years = [item["year"] for item in result["items"] if item["year"]]
            artists = sorted({item["artist"] for item in result["items"]})
            holiday = sum(
                1 for item in result["items"]
                if item.get("genre_family") == "holiday"
                or "christmas" in (item.get("genre") or "").lower()
            )
            print(f"\n{description!r}")
            print("  name:", station["name"], "seed:", station["families"])
            print("  related:", station["related_artists"])
            print("  count:", result["count"], "families:", families)
            print("  years:", (min(years), max(years)) if years else None,
                  "holiday:", holiday)
            print("  artists:", artists[:14])
            print("  warnings:", result["summary"]["warnings"])

        print("\n== Adversarial real-artist similarity ==")
        pairs = [
            ("Frank Sinatra", "50 Cent"),
            ("Green Day", "Cypress Hill"),
            ("Metallica", "Rihanna"),
            ("Tool", "A Perfect Circle"),
            ("Green Day", "Bad Religion"),
            ("Nirvana", "Pearl Jam"),
        ]
        for a, b in pairs:
            result = director.explain_similarity(conn, a, b)
            print(f"  {a} vs {b}: accepted={result['accepted']} "
                  f"score={result['score']} "
                  f"evidence={result.get('evidence', {}).get('shared_specific_families')} "
                  f"{result.get('evidence', {}).get('shared_genre_phrases')}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
