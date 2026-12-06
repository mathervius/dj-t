from __future__ import annotations

import json
from pathlib import Path

from app import knowledge, stations
from app.db import connect


def test_no_bundled_chart_dataset_is_present():
    assert not (Path("app/data") / "billboard_music_charts.json.gz").exists()
    assert "billboard_music_charts" in Path(".dockerignore").read_text()
    assert "billboard_music_charts" in Path(".gitignore").read_text()
    assert Path("docs/CHART_DATA.md").is_file()


def test_station_generation_without_chart_data_is_graceful(
    station_library, monkeypatch,
):
    monkeypatch.delenv("DJT_CHART_DATA", raising=False)
    conn = connect(station_library.db_path)
    try:
        summary = knowledge.ensure_music_knowledge(conn)
        assert summary["status"] == "unavailable"
        assert summary["records"] == 0
        assert conn.execute("SELECT count(*) FROM music_evidence").fetchone()[0] == 0

        station = stations.create_station(
            conn, description="90s radio hits", discovery=0, work_safe="off",
        )
        assert station["knowledge"]["require_verified"] is False
        assert station["knowledge"]["limited"] is True
        result = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 12,
        )
        assert result["count"] > 0

        plain = stations.create_station(
            conn, description="Alpha Rock", discovery=0, work_safe="off",
        )
        plain_result = stations.playlist(
            conn, stations.station_row(conn, plain["id"]), 12,
        )
        assert plain_result["count"] > 0
    finally:
        conn.close()


def test_existing_chart_evidence_survives_missing_bundle(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        first = knowledge.ensure_music_knowledge(conn)
        assert first["status"] == "ready"
        evidence_before = conn.execute(
            "SELECT count(*) FROM music_evidence"
        ).fetchone()[0]
        assert evidence_before == 6
        # Force a rematch path without a source file, as after removing an
        # operator-supplied bundle or upgrading an older image.
        monkeypatch.delenv("DJT_CHART_DATA", raising=False)
        details = conn.execute(
            "SELECT details_json FROM music_research_state"
        ).fetchone()[0]
        parsed = json.loads(details)
        parsed["track_count"] = -1
        conn.execute(
            "UPDATE music_research_state SET details_json=?",
            (json.dumps(parsed),),
        )
        second = knowledge.ensure_music_knowledge(conn)
        assert second["status"] == "ready"
        assert conn.execute("SELECT count(*) FROM music_evidence").fetchone()[0] == evidence_before
        # Repeating with no bundle remains ready and does not delete evidence.
        third = knowledge.ensure_music_knowledge(conn)
        assert third["status"] == "ready"
        assert conn.execute("SELECT count(*) FROM music_evidence").fetchone()[0] == evidence_before
    finally:
        conn.close()


def test_optional_chart_bundle_is_local_operator_input(station_library):
    # The fixture supplies a synthetic bundle through DJT_CHART_DATA.
    bundle = knowledge.chart_data_path()
    assert bundle is not None and bundle.is_file()
    assert bundle.parent != Path("app/data")
    conn = connect(station_library.db_path)
    try:
        summary = knowledge.ensure_music_knowledge(conn)
        assert summary["status"] == "ready"
        assert summary["records"] == 6
        assert summary["source"] == knowledge.BUNDLE_SOURCE
    finally:
        conn.close()


def test_ios_validation_endpoint_is_authenticated_and_read_only(station_library):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from app.main import create_app

    cfg = replace(station_library, auth_required=True)
    client = TestClient(create_app(cfg))
    assert client.get("/api/validation/ios").status_code == 401
    token = client.app.state.setup_token
    assert client.post("/api/setup/complete", json={
        "token": token, "username": "Admin", "password": "correct-horse-9",
        "start_scan": False,
    }).status_code == 200
    result = client.get("/api/validation/ios")
    assert result.status_code == 200
    body = result.json()
    assert body["ok"] is True
    assert body["authenticated"] is True
    assert body["user"]["username"] == "Admin"
    assert body["contract"]["claim_idempotent"] is True
    assert body["contract"]["complete_idempotent"] is True
    assert body["contract"]["browser_origin_not_required"] is True
    # The endpoint remains inside the normal auth middleware and does not grant
    # access to another account's data or bypass CSRF for unsafe requests.
    assert client.post("/api/validation/ios", headers={"Origin": "http://evil.example"}).status_code in {404, 405, 403}


def test_packaging_files_include_health_and_multiarch_support():
    dockerfile = Path("Dockerfile").read_text()
    compose = Path("compose.yaml").read_text()
    container = Path(".github/workflows/container.yml").read_text()
    tests = Path(".github/workflows/tests.yml").read_text()
    assert "HEALTHCHECK" in dockerfile
    assert "STOPSIGNAL SIGTERM" in dockerfile
    assert "timeout-graceful-shutdown" in dockerfile
    assert "healthcheck:" in compose
    assert "stop_grace_period:" in compose
    assert "init: true" in compose
    assert "linux/amd64,linux/arm64" in container
    assert "push: ${{ inputs.publish }}" in container
    assert "pytest" in tests
    assert Path("compose.build.yaml").is_file()
    assert "build:" in Path("compose.build.yaml").read_text()


def test_readme_covers_release_topics_and_uses_test_screenshots():
    readme = Path("README.md").read_text()
    for phrase in (
        "Your music. Your AI. Your radio.",
        "Quick start",
        "First-run setup",
        "AI and TTS providers",
        "Running without AI",
        "Music library",
        "Reverse proxy and HTTPS",
        "Native iOS app",
        "Backup, restore, and upgrades",
        "Troubleshooting",
        "Licensing and provider terms",
        "docs/screenshots/player-desktop.jpg",
        "docs/screenshots/player-mobile.jpg",
    ):
        assert phrase in readme
    assert "commercial support" in readme.lower()
    assert (Path("docs/screenshots") / "player-desktop.jpg").is_file()
    assert (Path("docs/screenshots") / "player-mobile.jpg").is_file()
    assert "apps.apple.com/us/app/dj-t/id6836889176" in readme
    assert "docs/screenshots/app-store-badge.svg" in readme
    assert (Path("docs/screenshots") / "app-store-badge.svg").is_file()
