from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from app import sessions
from app.db import connect, init_db, now_iso
from mutagen.id3 import ID3, TIT2
from mutagen.mp3 import MP3
from app.scanner import Scanner, ScanManager, recover_interrupted_scans


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    out = {}
    for path in root.rglob("*"):
        if path.is_file():
            st = path.stat()
            out[str(path)] = (st.st_mtime_ns, st.st_size)
    return out


def test_full_scan_metadata_and_artwork(scanned):
    conn = connect(scanned.db_path)
    try:
        rows = conn.execute("SELECT * FROM tracks ORDER BY artist, track_no").fetchall()
        assert len(rows) == 4
        first = rows[0]
        assert first["title"] == "First"
        assert first["artist"] == "Artist One"
        assert first["album"] == "Album A"
        assert first["year"] == 1999
        assert first["genre"] == "Rock"
        assert first["duration"] > 1.5
        assert first["artwork_id"] is not None
        # Folder art is used for the album that has no embedded picture.
        third = [r for r in rows if r["title"] == "Third"][0]
        assert third["artwork_id"] is not None
        # The corrupt file is recorded as a scan error, not a track.
        assert conn.execute("SELECT count(*) FROM scan_errors").fetchone()[0] >= 1
        # The embedded and folder images are byte-identical in this fixture, so
        # they deduplicate to one artwork row.
        assert conn.execute("SELECT count(*) FROM artworks").fetchone()[0] >= 1
    finally:
        conn.close()


def test_scan_does_not_modify_library(scanned):
    before = _snapshot(scanned.music_dir)
    Scanner(scanned).scan(full=True)
    after = _snapshot(scanned.music_dir)
    assert before == after


def test_incremental_scan_detects_changes_and_missing(scanned):
    conn = connect(scanned.db_path)
    try:
        before = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
        assert before == 4
    finally:
        conn.close()

    # Unchanged library: no metadata re-reads for valid rows.
    result = Scanner(scanned).scan(full=False)
    assert result["unchanged"] == 4
    assert result["added"] == 0

    # Touch one file -> one update.
    target = scanned.music_dir / "Artist One" / "Album A" / "02 - Second.mp3"
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    result = Scanner(scanned).scan(full=False)
    assert result["updated"] == 1

    # Delete one file -> it becomes unavailable, not deleted.
    missing_file = scanned.music_dir / "Artist Two" / "Album B" / "01 - Third.flac"
    missing_file.unlink()
    result = Scanner(scanned).scan(full=False)
    assert result["missing"] == 1
    conn = connect(scanned.db_path)
    try:
        row = conn.execute("SELECT available, missing_since FROM tracks WHERE path=?",
                           (str(missing_file),)).fetchone()
        assert row["available"] == 0
        assert row["missing_since"]
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 4
    finally:
        conn.close()


def test_interrupted_scan_is_marked(scanned):
    conn = connect(scanned.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO scan_runs(mode, roots, status, started_at) VALUES('full','[]','running',?)",
            (now_iso(),),
        )
        run_id = cur.lastrowid
    finally:
        conn.close()
    assert recover_interrupted_scans(scanned.db_path) == 1
    conn = connect(scanned.db_path)
    try:
        row = conn.execute("SELECT status FROM scan_runs WHERE id=?", (run_id,)).fetchone()
        assert row["status"] == "interrupted"
    finally:
        conn.close()


def test_scan_roots_subset(library):
    # A subset scan must not mark tracks outside the roots as missing.
    Scanner(library).scan(full=True)
    result = Scanner(library).scan(full=False, roots=["Artist One"])
    assert result["seen"] >= 2
    conn = connect(library.db_path)
    try:
        # Album B tracks are outside the scanned root and stay available.
        row = conn.execute(
            "SELECT available FROM tracks WHERE title IN ('Third','Fourth')"
        ).fetchall()
        assert all(r["available"] == 1 for r in row)
    finally:
        conn.close()



def test_incremental_scan_preserves_identity_and_enrichment_on_rename(scanned):
    conn = connect(scanned.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE title='Second'"
        ).fetchone()
        track_id = int(row["id"])
        old_uid = row["uid"]
        old_safety = row["safety_status"]
        old_path = Path(row["path"])
        new_path = old_path.parent.parent / "Moved" / old_path.name
        new_path.parent.mkdir(parents=True)
        old_path.rename(new_path)
        session_id = sessions.create_session(conn, "rename-queue")["id"]
        conn.execute(
            "INSERT INTO queue_items(session_id, position, kind, track_id, status) "
            "VALUES(?,1,'music',?,'queued')",
            (session_id, track_id),
        )
        conn.execute(
            "INSERT INTO play_history(session_id, track_id, started_at, completed) "
            "VALUES(?,?,?,1)", (session_id, track_id, now_iso()),
        )
        conn.execute(
            """INSERT INTO track_enrichment(
                   track_id,status,genre,confidence,created_at,updated_at)
               VALUES(?,'enriched','Rock',0.9,?,?)""",
            (track_id, now_iso(), now_iso()),
        )
        cur = conn.execute(
            """INSERT INTO music_evidence(
                   source,chart,evidence_type,artist,title,artist_key,title_key,
                   chart_years_json,year_start,year_end,peak_position,weeks_on_chart,
                   weeks_at_no1,confidence,status,provenance_json,method,version,
                   fetched_at,created_at,updated_at)
               VALUES('test_chart','test','test','Artist One','Second',
                      'artist one','second','[1999]',1999,1999,1,10,0,1.0,
                      'verified','{}','test',1,?,?,?)""",
            (now_iso(), now_iso(), now_iso()),
        )
        evidence_id = int(cur.lastrowid)
        conn.execute(
            """INSERT INTO track_music_evidence(
                   track_id,evidence_id,match_method,match_confidence,preferred,
                   notes_json,created_at)
               VALUES(?,?, 'exact',1.0,1,'{}',?)""",
            (track_id, evidence_id, now_iso()),
        )
        conn.execute(
            """INSERT INTO music_hit_tracks(
                   track_id,evidence_id,source,year_start,year_end,peak_position,
                   weeks_on_chart,preferred)
               VALUES(?,?,'test_chart',1999,1999,1,10,1)""",
            (track_id, evidence_id),
        )
        conn.commit()
    finally:
        conn.close()

    result = Scanner(scanned).scan(full=False)
    assert result["renamed"] == 1
    assert result["added"] == 0
    conn = connect(scanned.db_path)
    try:
        after = conn.execute(
            "SELECT * FROM tracks WHERE id=?", (track_id,)
        ).fetchone()
        assert after is not None
        assert after["uid"] == old_uid
        assert after["path"] == str(new_path)
        assert after["safety_status"] == old_safety
        assert conn.execute(
            "SELECT status FROM track_enrichment WHERE track_id=?", (track_id,)
        ).fetchone()["status"] == "enriched"
        assert conn.execute(
            "SELECT count(*) FROM play_history WHERE track_id=?", (track_id,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM track_music_evidence WHERE track_id=?", (track_id,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM music_hit_tracks WHERE track_id=?", (track_id,)
        ).fetchone()[0] == 1
        item = conn.execute(
            "SELECT track_id, status FROM queue_items WHERE session_id=?", (session_id,)
        ).fetchone()
        assert item["track_id"] == track_id
        assert item["status"] == "queued"
    finally:
        conn.close()


def test_scan_rejects_queued_items_for_removed_files(scanned):
    conn = connect(scanned.db_path)
    try:
        row = conn.execute(
            "SELECT id, path FROM tracks WHERE title='Fourth'"
        ).fetchone()
        track_id = int(row["id"])
        session_id = sessions.create_session(conn, "delete-queue")["id"]
        conn.execute(
            "INSERT INTO queue_items(session_id, position, kind, track_id, status) "
            "VALUES(?,1,'music',?,'queued')", (session_id, track_id),
        )
        conn.commit()
        Path(row["path"]).unlink()
    finally:
        conn.close()
    result = Scanner(scanned).scan(full=False)
    assert result["missing"] == 1
    conn = connect(scanned.db_path)
    try:
        item = conn.execute(
            "SELECT status, reason FROM queue_items WHERE session_id=?", (session_id,)
        ).fetchone()
        assert item["status"] == "rejected"
        assert "file unavailable" in item["reason"]
    finally:
        conn.close()


def test_daily_scan_schedule_is_configurable(station_library):
    conn = connect(station_library.db_path)
    try:
        conn.execute(
            "INSERT INTO scan_runs(mode, roots, status, started_at, finished_at) "
            "VALUES('incremental','[]','completed',?,?)",
            (now_iso(), now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    enabled = replace(station_library, scan_interval_hours=24)
    scanner = ScanManager(enabled)
    assert scanner._scan_due() is False
    status = scanner.status()["daily"]
    assert status["enabled"] is True
    assert status["thread_alive"] is False
    assert status["last_scan_at"]
    finished = datetime.fromisoformat(status["last_scan_at"])
    next_run = datetime.fromisoformat(status["next_scan_at"])
    assert timedelta(hours=23, minutes=59) <= next_run - finished <= timedelta(hours=24, minutes=1)
    disabled = replace(station_library, scan_interval_hours=0)
    scanner = ScanManager(disabled)
    assert scanner.start_daily() is None
    assert scanner.status()["daily"]["enabled"] is False



def test_incremental_scan_refreshes_changed_metadata_without_new_identity(scanned):
    conn = connect(scanned.db_path)
    try:
        before = conn.execute(
            "SELECT id, path FROM tracks WHERE title='Second'"
        ).fetchone()
        track_id = int(before["id"])
        path = Path(before["path"])
    finally:
        conn.close()

    audio = MP3(str(path), ID3=ID3)
    audio.tags.setall("TIT2", [TIT2(encoding=3, text="Second Renamed Tag")])
    audio.save()
    result = Scanner(scanned).scan(full=False)
    assert result["updated"] == 1
    assert result["added"] == 0
    conn = connect(scanned.db_path)
    try:
        after = conn.execute("SELECT id, title FROM tracks WHERE id=?", (track_id,)).fetchone()
        assert after is not None
        assert after["title"] == "Second Renamed Tag"
    finally:
        conn.close()


def test_incremental_scan_adds_new_file(scanned):
    source = scanned.music_dir / "Artist One" / "Album A" / "01 - First.mp3"
    target = scanned.music_dir / "Artist One" / "Album A" / "03 - New.mp3"
    target.write_bytes(source.read_bytes())
    result = Scanner(scanned).scan(full=False)
    assert result["added"] == 1
    conn = connect(scanned.db_path)
    try:
        assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == 5
    finally:
        conn.close()
