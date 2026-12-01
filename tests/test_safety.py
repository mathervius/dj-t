from __future__ import annotations

from app.db import connect
from app.safety import classify_track, contains_prohibited, policy_summary
from app.stations import catalog_safety


def test_profanity_variants_are_detected():
    for text in [
        "shit", "sh1t", "sh!t", "s h i t", "bullshit", "horseshit",
        "fuck", "f*ck", "f u c k", "f.u.c.k", "motherfucker", "fuckface",
        "fck", "sht",
    ]:
        assert contains_prohibited(text) == "profanity", text


def test_slur_variants_are_detected():
    for text in [
        "nigger", "n1gg3r", "n i g g a", "n*gger", "nigrah",
        "chink", "spic", "kike", "wetback", "gook", "coon",
        "raghead", "towelhead", "paki", "darky", "redskin",
    ]:
        assert contains_prohibited(text) == "slur", text


def test_narrow_policy_has_no_broader_categories():
    # These are common false positives or categories outside the narrow policy.
    for text in [
        "assassin", "class", "class hit", "shitake", "cocoon", "raccoon",
        "spicy", "Pakistan", "injunction", "squawk", "dark", "bass",
        "sex", "drugs", "violence", "murder", "gun", "damn", "hell",
    ]:
        assert contains_prohibited(text) is None, text


def test_three_valued_classification():
    # A tag alone is not evidence under the narrow work-music policy.
    status, reason, lyrics = classify_track("Clean", "Artist", "Album", None, 0)
    assert (status, reason, lyrics) == ("unknown", "clean_tag_only", False)

    status, reason, lyrics = classify_track("Clean", "Artist", "Album", None, None)
    assert (status, reason) == ("unknown", "no_evidence")

    status, reason, lyrics = classify_track("Clean", "Artist", "Album", None, 1)
    assert (status, reason) == ("unknown", "explicit_tag_only")

    status, reason, lyrics = classify_track("Clean", "Artist", "Album", "clean words", None)
    assert (status, reason, lyrics) == ("safe", "lyrics_clean", True)

    # Matched clean lyrics are sufficient even when a generic explicit tag is
    # present; the tag may refer to content outside this narrow policy.
    status, reason, _ = classify_track("Clean", "Artist", "Album", "clean words", 1)
    assert (status, reason) == ("safe", "lyrics_clean")

    status, reason, lyrics = classify_track(
        "Clean", "Artist", "Album", "this lyric says fuck", None
    )
    assert status == "unsafe" and reason == "profanity"

    status, reason, _ = classify_track("Shit Happens", "Artist", "Album", None, None)
    assert status == "unsafe" and reason == "profanity"


def test_policy_summary_counts():
    summary = policy_summary({"safe": 10, "unsafe": 2, "unknown": 8})
    assert summary["total"] == 20
    assert summary["policies"]["off"]["excluded"] == 0
    assert summary["policies"]["exclude_unsafe"]["excluded"] == 2
    assert summary["policies"]["exclude_unsafe"]["unknown_included"] == 8
    assert summary["policies"]["strict"]["excluded"] == 10
    assert summary["policies"]["strict"]["included"] == 10


def test_scanner_classifies_real_files(station_library):
    conn = connect(station_library.db_path)
    try:
        counts = dict(conn.execute(
            """SELECT COALESCE(safety_status,'unknown'), count(*) FROM tracks
               GROUP BY COALESCE(safety_status,'unknown')"""
        ).fetchall())
        assert counts.get("safe", 0) >= 2
        assert counts.get("unsafe", 0) >= 4
        assert counts.get("unknown", 0) >= 50
        assert conn.execute(
            "SELECT count(*) FROM tracks WHERE lyrics_available=1"
        ).fetchone()[0] >= 3
        # A metadata profanity is unsafe; a lyric-only profanity is too.
        row = conn.execute("SELECT safety_status FROM tracks WHERE title='Shit Happens'").fetchone()
        assert row["safety_status"] == "unsafe"
        row = conn.execute(
            "SELECT safety_status FROM tracks WHERE title='Alpha Rock Track 3'"
        ).fetchone()
        assert row["safety_status"] == "unsafe"
        # A clean tag is not proof of safety; a clean lyric match is.
        row = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE title='Clean Alpha'"
        ).fetchone()
        assert row["safety_status"] == "unknown"
        assert row["safety_reason"] == "clean_tag_only"
        row = conn.execute(
            "SELECT safety_status FROM tracks WHERE title='Alpha Rock Track 4'"
        ).fetchone()
        assert row["safety_status"] == "safe"
    finally:
        conn.close()

    conn = connect(station_library.db_path)
    try:
        summary = catalog_safety(conn)
        assert summary["total"] == 64
        assert summary["unknown"] > 0
        assert summary["policies"]["strict"]["included"] == summary["safe"]
        assert summary["policies"]["exclude_unsafe"]["excluded"] == summary["unsafe"]
        assert summary["lyrics_tracks"] >= 3
    finally:
        conn.close()


def test_classification_failure_does_not_drop_track(monkeypatch, tmp_path):
    from pathlib import Path
    import shutil

    from app.config import Config
    from app.db import init_db
    from app.scanner import Scanner

    music = tmp_path / "music"
    data = tmp_path / "data"
    music.mkdir()
    data.mkdir()
    try:
        from tests import conftest as _fixtures
    except ImportError:
        import conftest as _fixtures

    base = tmp_path / "base.mp3"
    _fixtures._tone(base, 1, 440)
    path = music / "A" / "track.mp3"
    path.parent.mkdir()
    shutil.copyfile(base, path)
    _fixtures._tag_mp3(path, title="Fine", artist="Artist", album="Album")
    cfg = Config(
        music_dir=music, data_dir=data, db_path=data / "djt.sqlite3",
        artwork_dir=data / "artwork", static_dir=Path("app/static"),
        auth_required=False, scan_workers=1,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    def boom(*args, **kwargs):
        raise RuntimeError("classifier down")

    monkeypatch.setattr("app.scanner.classify_track", boom)
    result = Scanner(cfg).scan(full=True)
    assert result["added"] == 1
    conn = connect(cfg.db_path)
    try:
        row = conn.execute("SELECT safety_status, safety_reason FROM tracks").fetchone()
        assert row["safety_status"] == "unknown"
        assert row["safety_reason"] == "classification_error"
    finally:
        conn.close()
