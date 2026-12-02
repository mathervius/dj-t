"""SQLite access, schema, and small helpers.

The schema is deliberately small and uses SQLite's WAL mode. Every request uses
its own connection; long scans use one connection with batched transactions.
No query in the application is allowed to materialize the full catalog.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 13

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artworks (
    id INTEGER PRIMARY KEY,
    sha1 TEXT UNIQUE NOT NULL,
    path TEXT NOT NULL,
    mime TEXT,
    size INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY,
    uid TEXT UNIQUE NOT NULL,
    path TEXT UNIQUE NOT NULL,
    rel_path TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    album TEXT,
    album_artist TEXT,
    year INTEGER,
    track_no INTEGER,
    disc_no INTEGER,
    genre TEXT,
    duration REAL,
    sample_rate INTEGER,
    channels INTEGER,
    bitrate INTEGER,
    format TEXT,
    size INTEGER,
    mtime_ns INTEGER,
    inode INTEGER,
    device INTEGER,
    artwork_id INTEGER REFERENCES artworks(id),
    explicit_tag INTEGER,
    base_genre_family TEXT,
    base_genre_family2 TEXT,
    genre_family TEXT,
    genre_family2 TEXT,
    subgenre TEXT,
    moods_json TEXT NOT NULL DEFAULT '[]',
    energy REAL,
    enrichment_source TEXT,
    enrichment_confidence REAL,
    enrichment_updated_at TEXT,
    base_safety_status TEXT,
    base_safety_reason TEXT,
    safety_status TEXT,
    safety_reason TEXT,
    safety_source TEXT,
    safety_confidence REAL,
    safety_checked_at TEXT,
    safety_version INTEGER NOT NULL DEFAULT 0,
    lyrics_available INTEGER NOT NULL DEFAULT 0,
    available INTEGER NOT NULL DEFAULT 1,
    missing_since TEXT,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tracks_genre ON tracks(genre COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tracks_year ON tracks(year);
CREATE INDEX IF NOT EXISTS idx_tracks_available ON tracks(available);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_album ON tracks(artist COLLATE NOCASE, album COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    seed_type TEXT NOT NULL DEFAULT 'mixed',
    profile_json TEXT NOT NULL DEFAULT '{}',
    discovery INTEGER NOT NULL DEFAULT 0
        CHECK (discovery BETWEEN 0 AND 3),
    work_safe TEXT NOT NULL DEFAULT 'off'
        CHECK (work_safe IN ('off', 'exclude_unsafe', 'strict')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title, artist, album,
    content='tracks',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS tracks_ai AFTER INSERT ON tracks BEGIN
    INSERT INTO tracks_fts(rowid, title, artist, album)
    VALUES (new.id, new.title, new.artist, new.album);
END;

CREATE TRIGGER IF NOT EXISTS tracks_ad AFTER DELETE ON tracks BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist, album)
    VALUES ('delete', old.id, old.title, old.artist, old.album);
END;

CREATE TRIGGER IF NOT EXISTS tracks_au AFTER UPDATE OF title, artist, album ON tracks BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist, album)
    VALUES ('delete', old.id, old.title, old.artist, old.album);
    INSERT INTO tracks_fts(rowid, title, artist, album)
    VALUES (new.id, new.title, new.artist, new.album);
END;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id INTEGER PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    token TEXT UNIQUE NOT NULL,
    name TEXT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    state TEXT NOT NULL DEFAULT 'idle'
        CHECK (state IN ('idle', 'playing', 'paused', 'stopped')),
    current_item_id INTEGER,
    position_seconds REAL NOT NULL DEFAULT 0,
    last_progress_at TEXT,
    station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commentary_segments (
    id INTEGER PRIMARY KEY,
    cache_key TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('dj','weather')),
    text TEXT NOT NULL,
    audio_path TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'audio/mpeg',
    duration REAL,
    source_json TEXT NOT NULL DEFAULT '{}',
    confidence REAL NOT NULL DEFAULT 0,
    method TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    hour_key TEXT,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

CREATE TABLE IF NOT EXISTS commentary_history (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    segment_id INTEGER REFERENCES commentary_segments(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
    hour_key TEXT,
    status TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_dj_prefs (
    session_id INTEGER PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    dj_enabled INTEGER NOT NULL DEFAULT 1,
    frequency TEXT NOT NULL DEFAULT 'normal'
        CHECK (frequency IN ('low','normal','high')),
    weather_enabled INTEGER NOT NULL DEFAULT 1,
    weather_zip TEXT NOT NULL DEFAULT '',
    sponsors_enabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sponsor_history (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    sponsor_key TEXT NOT NULL,
    sponsor_name TEXT NOT NULL,
    script TEXT NOT NULL,
    event TEXT,
    hour_key TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sponsor_history_session
    ON sponsor_history(session_id, id DESC);

CREATE TABLE IF NOT EXISTS commentary_pending (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('dj','weather')),
    segment_id INTEGER NOT NULL REFERENCES commentary_segments(id) ON DELETE CASCADE,
    context_key TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, kind)
);

CREATE TABLE IF NOT EXISTS commentary_text_cache (
    cache_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT,
    confidence REAL NOT NULL DEFAULT 0,
    method TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_cache (
    zip TEXT PRIMARY KEY,
    place TEXT,
    latitude REAL,
    longitude REAL,
    source_url TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue_items (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'music' CHECK (kind IN ('music','commentary')),
    track_id INTEGER REFERENCES tracks(id),
    segment_id INTEGER REFERENCES commentary_segments(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'playing', 'played', 'skipped', 'rejected')),
    reason TEXT,
    station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
    started_at TEXT,
    ended_at TEXT,
    CHECK ((kind='music' AND track_id IS NOT NULL) OR (kind='commentary' AND segment_id IS NOT NULL)),
    UNIQUE(session_id, position)
);

CREATE INDEX IF NOT EXISTS idx_queue_session_status
    ON queue_items(session_id, status, position);
CREATE INDEX IF NOT EXISTS idx_commentary_history_session
    ON commentary_history(session_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_commentary_pending_session
    ON commentary_pending(session_id, kind);
CREATE INDEX IF NOT EXISTS idx_commentary_segments_created
    ON commentary_segments(created_at);

CREATE TABLE IF NOT EXISTS play_history (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
    started_at TEXT,
    ended_at TEXT,
    completed INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_history_session
    ON play_history(session_id, id DESC);

CREATE TABLE IF NOT EXISTS artist_enrichment (
    artist_key TEXT PRIMARY KEY,
    artist_name TEXT NOT NULL,
    mbid TEXT,
    genres_json TEXT NOT NULL DEFAULT '[]',
    families_json TEXT NOT NULL DEFAULT '[]',
    moods_json TEXT NOT NULL DEFAULT '[]',
    energy REAL,
    related_json TEXT NOT NULL DEFAULT '[]',
    influences_json TEXT NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL DEFAULT 0,
    source TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    method TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','enriched','reviewed','stale','error')),
    manual_override INTEGER NOT NULL DEFAULT 0,
    override_json TEXT,
    last_enriched_at TEXT,
    last_checked_at TEXT,
    retry_after TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS artist_similarity (
    artist_key TEXT NOT NULL,
    similar_key TEXT NOT NULL,
    similar_name TEXT NOT NULL,
    score REAL NOT NULL,
    confidence REAL NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    method TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (artist_key, similar_key)
);

CREATE TABLE IF NOT EXISTS track_enrichment (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    artist_key TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','enriched','reviewed','stale','error')),
    genre TEXT,
    subgenre TEXT,
    family TEXT,
    family2 TEXT,
    moods_json TEXT NOT NULL DEFAULT '[]',
    energy REAL,
    confidence REAL NOT NULL DEFAULT 0,
    source TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    method TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    recording_mbid TEXT,
    release_mbid TEXT,
    lyrics_source TEXT,
    lyrics_match REAL,
    lyrics_explicit TEXT,
    safety_status TEXT,
    safety_confidence REAL,
    safety_source TEXT,
    safety_evidence_json TEXT NOT NULL DEFAULT '{}',
    safety_method TEXT,
    safety_version INTEGER NOT NULL DEFAULT 0,
    safety_checked_at TEXT,
    manual_override INTEGER NOT NULL DEFAULT 0,
    override_json TEXT,
    file_mtime_ns INTEGER,
    file_size INTEGER,
    last_enriched_at TEXT,
    last_checked_at TEXT,
    retry_after TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS track_lyrics (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    lyrics_text TEXT,
    source TEXT NOT NULL DEFAULT 'none',
    source_url TEXT,
    status TEXT NOT NULL DEFAULT 'missing'
        CHECK (status IN (
            'complete','partial','missing','ambiguous','instrumental',
            'unverified_source','error'
        )),
    match_score REAL,
    is_synced INTEGER NOT NULL DEFAULT 0,
    manual_override INTEGER NOT NULL DEFAULT 0,
    lyrics_hash TEXT,
    chars INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    safety_status TEXT,
    safety_reason TEXT,
    safety_confidence REAL,
    safety_source TEXT,
    safety_evidence_json TEXT NOT NULL DEFAULT '{}',
    safety_version INTEGER NOT NULL DEFAULT 0,
    safety_checked_at TEXT,
    retry_after TEXT,
    last_error TEXT,
    fetched_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_track_lyrics_status
    ON track_lyrics(status, retry_after);
CREATE INDEX IF NOT EXISTS idx_track_lyrics_source
    ON track_lyrics(source);

CREATE TABLE IF NOT EXISTS metadata_jobs (
    id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    scope TEXT NOT NULL,
    artist TEXT,
    album TEXT,
    track_uid TEXT,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN (
            'queued','processing','completed','partially_completed','failed'
        )),
    reason TEXT,
    requested_tracks INTEGER NOT NULL DEFAULT 0,
    processed_tracks INTEGER NOT NULL DEFAULT 0,
    lyrics_found INTEGER NOT NULL DEFAULT 0,
    metadata_updated INTEGER NOT NULL DEFAULT 0,
    skipped_tracks INTEGER NOT NULL DEFAULT 0,
    failed_tracks INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS metadata_job_tracks (
    job_id INTEGER NOT NULL REFERENCES metadata_jobs(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    uid TEXT NOT NULL,
    initial_lyrics_status TEXT,
    initial_enriched INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','processing','completed','skipped','failed')),
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(job_id, track_id)
);

CREATE INDEX IF NOT EXISTS idx_metadata_jobs_status
    ON metadata_jobs(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_metadata_job_tracks_uid
    ON metadata_job_tracks(uid, state);

CREATE TABLE IF NOT EXISTS research_queue (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('artist','track')),
    key TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    force INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','running','done','failed','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error TEXT,
    UNIQUE(kind, key)
);

CREATE TABLE IF NOT EXISTS research_cache (
    cache_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT NOT NULL,
    retry_after TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS research_stats (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    roots TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    seen INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    unchanged INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    message TEXT
);

CREATE TABLE IF NOT EXISTS scan_errors (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES scan_runs(id) ON DELETE CASCADE,
    path TEXT,
    error TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

MUSIC_KNOWLEDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS music_evidence (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    chart TEXT NOT NULL,
    evidence_type TEXT NOT NULL,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    artist_key TEXT NOT NULL,
    title_key TEXT NOT NULL,
    chart_years_json TEXT NOT NULL DEFAULT '[]',
    year_start INTEGER,
    year_end INTEGER,
    peak_position INTEGER,
    weeks_on_chart INTEGER NOT NULL DEFAULT 0,
    weeks_at_no1 INTEGER NOT NULL DEFAULT 0,
    first_chart_date TEXT,
    last_chart_date TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    status TEXT NOT NULL DEFAULT 'verified',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    method TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    fetched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, chart, artist_key, title_key)
);

CREATE TABLE IF NOT EXISTS track_music_evidence (
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    evidence_id INTEGER NOT NULL REFERENCES music_evidence(id) ON DELETE CASCADE,
    match_method TEXT NOT NULL,
    match_confidence REAL NOT NULL DEFAULT 0,
    preferred INTEGER NOT NULL DEFAULT 0,
    notes_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (track_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS music_hit_tracks (
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    evidence_id INTEGER NOT NULL REFERENCES music_evidence(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    year_start INTEGER,
    year_end INTEGER,
    peak_position INTEGER,
    weeks_on_chart INTEGER NOT NULL DEFAULT 0,
    preferred INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (track_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS music_research_state (
    source TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'empty',
    version INTEGER NOT NULL DEFAULT 0,
    records INTEGER NOT NULL DEFAULT 0,
    matched_entries INTEGER NOT NULL DEFAULT 0,
    matched_tracks INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    imported_at TEXT,
    matched_at TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_music_evidence_source_year
    ON music_evidence(source, year_start, year_end);
CREATE INDEX IF NOT EXISTS idx_music_evidence_keys
    ON music_evidence(artist_key, title_key);
CREATE INDEX IF NOT EXISTS idx_track_music_evidence_track
    ON track_music_evidence(track_id, preferred);
CREATE INDEX IF NOT EXISTS idx_track_music_evidence_evidence
    ON track_music_evidence(evidence_id);
CREATE INDEX IF NOT EXISTS idx_music_hit_track
    ON music_hit_tracks(track_id, source, year_start, year_end);
"""

SCHEMA += MUSIC_KNOWLEDGE_SCHEMA


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = str(db_path)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


_M2_COLUMNS = {
    "tracks": (
        ("genre_family", "TEXT"),
        ("genre_family2", "TEXT"),
        ("safety_status", "TEXT"),
        ("safety_reason", "TEXT"),
        ("safety_version", "INTEGER NOT NULL DEFAULT 0"),
        ("lyrics_available", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "sessions": (("station_id", "INTEGER"),),
    "queue_items": (("station_id", "INTEGER"),),
    "play_history": (("station_id", "INTEGER"),),
}

_M3_COLUMNS = {
    "research_queue": (("force", "INTEGER NOT NULL DEFAULT 0"),),
    "sessions": (("position_seconds", "REAL NOT NULL DEFAULT 0"),),
    "tracks": (
        ("base_genre_family", "TEXT"),
        ("base_genre_family2", "TEXT"),
        ("subgenre", "TEXT"),
        ("moods_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("energy", "REAL"),
        ("enrichment_source", "TEXT"),
        ("enrichment_confidence", "REAL"),
        ("enrichment_updated_at", "TEXT"),
        ("base_safety_status", "TEXT"),
        ("base_safety_reason", "TEXT"),
        ("safety_source", "TEXT"),
        ("safety_confidence", "REAL"),
        ("safety_checked_at", "TEXT"),
    ),
}

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tracks_genre_family ON tracks(genre_family);
CREATE INDEX IF NOT EXISTS idx_tracks_genre_family2 ON tracks(genre_family2);
CREATE INDEX IF NOT EXISTS idx_tracks_family_year ON tracks(genre_family, year);
CREATE INDEX IF NOT EXISTS idx_tracks_family2_year ON tracks(genre_family2, year);
CREATE INDEX IF NOT EXISTS idx_tracks_safety ON tracks(safety_status, available);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_year ON tracks(artist COLLATE NOCASE, year);
CREATE INDEX IF NOT EXISTS idx_stations_updated ON stations(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_station ON sessions(station_id);
CREATE INDEX IF NOT EXISTS idx_queue_session_station ON queue_items(session_id, station_id);
CREATE INDEX IF NOT EXISTS idx_history_station ON play_history(station_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tracks_base_family ON tracks(base_genre_family);
CREATE INDEX IF NOT EXISTS idx_tracks_base_family2 ON tracks(base_genre_family2);
CREATE INDEX IF NOT EXISTS idx_tracks_safety_source ON tracks(safety_source, safety_status);
CREATE INDEX IF NOT EXISTS idx_artist_enrichment_status ON artist_enrichment(status, retry_after);
CREATE INDEX IF NOT EXISTS idx_artist_similarity_name ON artist_similarity(artist_key, score DESC);
CREATE INDEX IF NOT EXISTS idx_track_enrichment_status ON track_enrichment(status, retry_after);
CREATE INDEX IF NOT EXISTS idx_track_enrichment_artist ON track_enrichment(artist_key);
CREATE INDEX IF NOT EXISTS idx_research_queue_state ON research_queue(state, priority DESC, id);
CREATE INDEX IF NOT EXISTS idx_research_cache_source ON research_cache(source, fetched_at);
CREATE INDEX IF NOT EXISTS idx_commentary_history_session ON commentary_history(session_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_commentary_pending_session ON commentary_pending(session_id, kind);
CREATE INDEX IF NOT EXISTS idx_commentary_segments_created ON commentary_segments(created_at);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_v2(conn: sqlite3.Connection) -> None:
    for table, columns in _M2_COLUMNS.items():
        existing = _table_columns(conn, table)
        for name, ddl in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """Add commentary tables and make queue items support finite speech clips."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS commentary_segments (
        id INTEGER PRIMARY KEY,
        cache_key TEXT UNIQUE NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('dj','weather')),
        text TEXT NOT NULL,
        audio_path TEXT NOT NULL,
        content_type TEXT NOT NULL DEFAULT 'audio/mpeg',
        duration REAL,
        source_json TEXT NOT NULL DEFAULT '{}',
        confidence REAL NOT NULL DEFAULT 0,
        method TEXT,
        version INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_used_at TEXT
    );
    CREATE TABLE IF NOT EXISTS commentary_history (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        segment_id INTEGER REFERENCES commentary_segments(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
        hour_key TEXT,
        status TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS session_dj_prefs (
        session_id INTEGER PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        dj_enabled INTEGER NOT NULL DEFAULT 1,
        frequency TEXT NOT NULL DEFAULT 'normal'
            CHECK (frequency IN ('low','normal','high')),
        weather_enabled INTEGER NOT NULL DEFAULT 1,
        weather_zip TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS commentary_pending (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('dj','weather')),
        segment_id INTEGER NOT NULL REFERENCES commentary_segments(id) ON DELETE CASCADE,
        context_key TEXT,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(session_id, kind)
    );
    CREATE TABLE IF NOT EXISTS commentary_text_cache (
        cache_key TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        source TEXT,
        confidence REAL NOT NULL DEFAULT 0,
        method TEXT,
        version INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS weather_cache (
        zip TEXT PRIMARY KEY,
        place TEXT,
        latitude REAL,
        longitude REAL,
        source_url TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        fetched_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_commentary_history_session
        ON commentary_history(session_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_commentary_pending_session
        ON commentary_pending(session_id, kind);
    CREATE INDEX IF NOT EXISTS idx_commentary_segments_created
        ON commentary_segments(created_at);
    """)
    columns = _table_columns(conn, "queue_items")
    if "segment_id" not in columns or "kind" not in columns:
        # A prior interrupted migration may have left the staging table behind.
        conn.execute("DROP TABLE IF EXISTS queue_items_v6")
        # Old queues may reference a station that was deleted before FK checks
        # were consistently enforced; clear only those dangling links.
        conn.execute(
            "UPDATE queue_items SET station_id=NULL WHERE station_id IS NOT NULL "
            "AND station_id NOT IN (SELECT id FROM stations)"
        )
        # Rebuild so track_id can be null for commentary queue items while
        # preserving every existing music queue row and its station linkage.
        conn.executescript("""
        CREATE TABLE queue_items_v6 (
            id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'music' CHECK (kind IN ('music','commentary')),
            track_id INTEGER REFERENCES tracks(id),
            segment_id INTEGER REFERENCES commentary_segments(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'playing', 'played', 'skipped', 'rejected')),
            reason TEXT,
            station_id INTEGER REFERENCES stations(id) ON DELETE SET NULL,
            started_at TEXT,
            ended_at TEXT,
            CHECK ((kind='music' AND track_id IS NOT NULL) OR (kind='commentary' AND segment_id IS NOT NULL)),
            UNIQUE(session_id, position)
        );
        INSERT INTO queue_items_v6(
            id, session_id, position, kind, track_id, segment_id, status, reason,
            station_id, started_at, ended_at)
        SELECT id, session_id, position, 'music', track_id, NULL, status, reason,
               station_id, started_at, ended_at
        FROM queue_items;
        DROP TABLE queue_items;
        ALTER TABLE queue_items_v6 RENAME TO queue_items;
        CREATE INDEX IF NOT EXISTS idx_queue_session_status
            ON queue_items(session_id, status, position);
        CREATE INDEX IF NOT EXISTS idx_queue_session_station
            ON queue_items(session_id, station_id);
        """)
    now = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO session_dj_prefs(session_id, updated_at) "
        "SELECT id, ? FROM sessions", (now,),
    )


def _migrate_v7(conn: sqlite3.Connection) -> None:
    """Add accounts and persistent login sessions without touching playback."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        username TEXT UNIQUE NOT NULL COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS auth_sessions (
        id INTEGER PRIMARY KEY,
        token_hash TEXT UNIQUE NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
    """)


def _migrate_v5(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS artist_similarity (
        artist_key TEXT NOT NULL,
        similar_key TEXT NOT NULL,
        similar_name TEXT NOT NULL,
        score REAL NOT NULL,
        confidence REAL NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        method TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (artist_key, similar_key)
    );
    CREATE INDEX IF NOT EXISTS idx_artist_similarity_name
        ON artist_similarity(artist_key, score DESC);
    """)


def _migrate_v4(conn: sqlite3.Connection) -> None:
    existing = _table_columns(conn, "sessions")
    if "position_seconds" not in existing:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN position_seconds REAL NOT NULL DEFAULT 0"
        )


def _migrate_v13(conn: sqlite3.Connection) -> None:
    """Link playback sessions to accounts for per-user ownership.

    Existing sessions stay unowned until a listener or administrator accesses
    them; that preserves active clients across the upgrade without pretending
    the old data can prove ownership.
    """
    columns = _table_columns(conn, "sessions")
    if "user_id" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN user_id INTEGER "
            "REFERENCES users(id) ON DELETE SET NULL"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, updated_at)"
    )


def _migrate_v12(conn: sqlite3.Connection) -> None:
    existing = _table_columns(conn, "sessions")
    if "last_progress_at" not in existing:
        conn.execute("ALTER TABLE sessions ADD COLUMN last_progress_at TEXT")


def _migrate_v3(conn: sqlite3.Connection) -> None:
    for table, columns in _M3_COLUMNS.items():
        existing = _table_columns(conn, table)
        for name, ddl in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # The effective genre family starts as the tag-derived family. Enrichment
    # may later replace it; the base stays for fallback and provenance.
    conn.execute(
        "UPDATE tracks SET base_genre_family=COALESCE(genre_family,'other'), "
        "base_genre_family2=genre_family2"
    )
    # M2 treated a clean tag as safe and an explicit tag as unsafe. M3 policy is
    # narrower: a tag alone is never sufficient evidence. Safe/unsafe now need
    # lyrics or direct metadata evidence; tag-only rows become unknown.
    conn.execute(
        """
        UPDATE tracks SET
            base_safety_status = CASE
                WHEN lyrics_available=1 AND safety_status='safe' THEN 'safe'
                WHEN lyrics_available=1 AND safety_status='unsafe'
                     AND safety_reason IN ('profanity','slur') THEN 'unsafe'
                WHEN lyrics_available=0 AND safety_status='unsafe'
                     AND safety_reason IN ('profanity','slur') THEN 'unsafe'
                ELSE 'unknown'
            END,
            base_safety_reason = CASE
                WHEN lyrics_available=1 AND safety_status='safe' THEN 'lyrics_clean'
                WHEN safety_status='unsafe' AND safety_reason IN ('profanity','slur')
                     THEN safety_reason
                WHEN explicit_tag IS NOT NULL THEN 'tag_only'
                ELSE 'no_evidence'
            END
        """
    )
    conn.execute(
        """
        UPDATE tracks SET
            safety_status=base_safety_status,
            safety_reason=base_safety_reason,
            safety_source = CASE
                WHEN base_safety_status='safe' THEN 'local_lyrics'
                WHEN base_safety_status='unsafe' AND lyrics_available=1
                     THEN 'local_lyrics_or_metadata'
                WHEN base_safety_status='unsafe' THEN 'local_metadata'
                ELSE 'none'
            END,
            safety_confidence = CASE
                WHEN base_safety_status='safe' THEN 0.75
                WHEN base_safety_status='unsafe' THEN 0.9
                ELSE 0.0
            END,
            safety_checked_at=COALESCE(safety_checked_at, updated_at),
            safety_version=3
        """
    )
    conn.execute("DROP TRIGGER IF EXISTS tracks_au")
    conn.execute(
        """
        CREATE TRIGGER tracks_au AFTER UPDATE OF title, artist, album ON tracks BEGIN
            INSERT INTO tracks_fts(tracks_fts, rowid, title, artist, album)
            VALUES ('delete', old.id, old.title, old.artist, old.album);
            INSERT INTO tracks_fts(rowid, title, artist, album)
            VALUES (new.id, new.title, new.artist, new.album);
        END
        """
    )


def _migrate_v8(conn: sqlite3.Connection) -> None:
    conn.executescript(MUSIC_KNOWLEDGE_SCHEMA)


def _migrate_v9(conn: sqlite3.Connection) -> None:
    """Add sponsor preferences/history without rebuilding commentary tables."""
    columns = _table_columns(conn, "session_dj_prefs")
    if "sponsors_enabled" not in columns:
        conn.execute(
            "ALTER TABLE session_dj_prefs ADD COLUMN "
            "sponsors_enabled INTEGER NOT NULL DEFAULT 0"
        )
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sponsor_history (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        sponsor_key TEXT NOT NULL,
        sponsor_name TEXT NOT NULL,
        script TEXT NOT NULL,
        event TEXT,
        hour_key TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_sponsor_history_session
        ON sponsor_history(session_id, id DESC);
    """)


def _migrate_v10(conn: sqlite3.Connection) -> None:
    """Persist lyrics and their deterministic safety evidence."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS track_lyrics (
        track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
        lyrics_text TEXT,
        source TEXT NOT NULL DEFAULT 'none',
        source_url TEXT,
        status TEXT NOT NULL DEFAULT 'missing'
            CHECK (status IN (
                'complete','partial','missing','ambiguous','instrumental',
                'unverified_source','error'
            )),
        match_score REAL,
        is_synced INTEGER NOT NULL DEFAULT 0,
        manual_override INTEGER NOT NULL DEFAULT 0,
        lyrics_hash TEXT,
        chars INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 0,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        safety_status TEXT,
        safety_reason TEXT,
        safety_confidence REAL,
        safety_source TEXT,
        safety_evidence_json TEXT NOT NULL DEFAULT '{}',
        safety_version INTEGER NOT NULL DEFAULT 0,
        safety_checked_at TEXT,
        retry_after TEXT,
        last_error TEXT,
        fetched_at TEXT,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_track_lyrics_status
        ON track_lyrics(status, retry_after);
    CREATE INDEX IF NOT EXISTS idx_track_lyrics_source
        ON track_lyrics(source);
    """)


def _migrate_v11(conn: sqlite3.Connection) -> None:
    """Persist manual metadata-control-center jobs and their track progress."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS metadata_jobs (
        id INTEGER PRIMARY KEY,
        mode TEXT NOT NULL,
        scope TEXT NOT NULL,
        artist TEXT,
        album TEXT,
        track_uid TEXT,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN (
                'queued','processing','completed','partially_completed','failed'
            )),
        reason TEXT,
        requested_tracks INTEGER NOT NULL DEFAULT 0,
        processed_tracks INTEGER NOT NULL DEFAULT 0,
        lyrics_found INTEGER NOT NULL DEFAULT 0,
        metadata_updated INTEGER NOT NULL DEFAULT 0,
        skipped_tracks INTEGER NOT NULL DEFAULT 0,
        failed_tracks INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT,
        details_json TEXT NOT NULL DEFAULT '{}'
    );
    CREATE TABLE IF NOT EXISTS metadata_job_tracks (
        job_id INTEGER NOT NULL REFERENCES metadata_jobs(id) ON DELETE CASCADE,
        track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        uid TEXT NOT NULL,
        initial_lyrics_status TEXT,
        initial_enriched INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK (state IN ('queued','processing','completed','skipped','failed')),
        error TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(job_id, track_id)
    );
    CREATE INDEX IF NOT EXISTS idx_metadata_jobs_status
        ON metadata_jobs(status, updated_at);
    CREATE INDEX IF NOT EXISTS idx_metadata_job_tracks_uid
        ON metadata_job_tracks(uid, state);
    """)


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
        else:
            version = int(row["value"])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Unsupported schema version {version} (expected {SCHEMA_VERSION})"
                )
            if version < 2:
                _migrate_v2(conn)
            if version < 3:
                _migrate_v3(conn)
            if version < 4:
                _migrate_v4(conn)
            if version < 5:
                _migrate_v5(conn)
            if version < 6:
                _migrate_v6(conn)
            if version < 7:
                _migrate_v7(conn)
            if version < 8:
                _migrate_v8(conn)
            if version < 9:
                _migrate_v9(conn)
            if version < 10:
                _migrate_v10(conn)
            if version < 11:
                _migrate_v11(conn)
            if version < 12:
                _migrate_v12(conn)
            if version < 13:
                _migrate_v13(conn)
            if version != SCHEMA_VERSION:
                conn.execute(
                    "UPDATE meta SET value=? WHERE key='schema_version'",
                    (str(SCHEMA_VERSION),),
                )
        conn.executescript(_INDEXES)
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
