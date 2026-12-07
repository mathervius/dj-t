"""Stations: deterministic parsing, profiles, and coherent selection.

The station engine is deliberately deterministic and metadata-only. It does not
call an LLM, an embedding service, or an audio classifier. Moods are a family /
era heuristic because the catalog has no acoustic features; that limitation is
reported honestly.

Selection rules:
- hard genre-family, artist, era, exclusion, and work-safe gates
- discovery 0 never leaves the core families (OFF by default)
- discovery 1-3 add adjacent families with a hard share cap
- no track repeat in the recent station history, artist spacing, album spacing
- bounded candidate queries (<= 320 rows per pick), never the full catalog
"""
from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Iterable

from . import director, knowledge
from .catalog import track_payload
from .db import now_iso, tx
from .genres import (
    FAMILY_LABELS,
    FAMILY_SYNONYMS,
    IDENTITY_CLUSTERS,
    MOOD_KEYWORDS,
    adjacent_families,
    detect_families,
    detect_moods,
    family_label,
    family_compat,
    genre_families,
    mood_identity_families,
    normalize_text,
    same_identity,
)
from .safety import (
    POLICY_LABELS,
    SAFETY_VERSION,
    classify_track,
    policy_sql,
    policy_summary,
    validate_policy,
)

logger = logging.getLogger("djt.stations")

CANDIDATE_LIMIT = 320
MAX_RELATED = 40
MAX_HISTORY = 200
PARSER_VERSION = 3
MIN_LANE_TRACKS = 4

# Words that are also artists but should not be extracted from a bare genre /
# mood phrase. Explicit artist fields bypass this.
_COMMON_WORDS: set[str] = set()
for _syns in FAMILY_SYNONYMS.values():
    for _syn in _syns:
        _COMMON_WORDS.update(normalize_text(_syn).split())
for _family in FAMILY_LABELS:
    _COMMON_WORDS.update(normalize_text(family_label(_family)).split())
for _keywords in MOOD_KEYWORDS.values():
    for _kw in _keywords:
        _COMMON_WORDS.update(normalize_text(_kw).split())
_GENERIC_ARTIST_WORDS = set(_COMMON_WORDS) | {
    "music", "songs", "song", "bands", "band", "artists", "artist",
    "something", "like", "more", "less", "heavy", "heavier", "heaviest",
    "hard", "harder", "light", "lighter", "upbeat", "chill",
}


# ---------------------------------------------------------------------------
# Station persistence
# ---------------------------------------------------------------------------


def station_row(conn: sqlite3.Connection, station_id: int):
    return conn.execute("SELECT * FROM stations WHERE id=?", (station_id,)).fetchone()


def _load_profile(row) -> dict:
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except (TypeError, ValueError):
        profile = {}
    profile.setdefault("families", [])
    profile.setdefault("family_weights", {})
    profile.setdefault("adjacent_families", {})
    profile.setdefault("related_artists", [])
    profile.setdefault("artists", [])
    profile.setdefault("moods", [])
    profile.setdefault("exclude_families", [])
    profile.setdefault("fallback", False)
    profile.setdefault("year_min", None)
    profile.setdefault("year_max", None)
    profile.setdefault("year_ranges", [])
    profile.setdefault("subgenres", [])
    profile.setdefault("subgenre_gated", False)
    profile.setdefault("exclude_artists", [])
    profile.setdefault("reincluded_families", [])
    profile.setdefault("filter_warnings", [])
    profile.setdefault("exclude_year_ranges", [])
    profile.setdefault("energy_min", None)
    profile.setdefault("energy_max", None)
    profile.setdefault("familiarity", 0)
    profile.setdefault("holiday_allowed", False)
    profile.setdefault("intent", {})
    profile.setdefault("explicit_genres", [])
    profile.setdefault("lanes", [])
    profile.setdefault("popularity", None)
    profile.setdefault("chart_intent", {})
    profile.setdefault("original_description", "")
    profile.setdefault("refinement_history", [])
    return profile


def station_brief(row) -> dict | None:
    if row is None:
        return None
    profile = _load_profile(row)
    popularity = _profile_popularity(profile, row["description"] or "")
    suggested_name = _name_for(
        row["description"] or "", row["seed_type"],
        list(profile.get("artists", [])), list(profile.get("families", [])),
        list(profile.get("moods", [])), list(profile.get("year_ranges", [])),
        requested_artists=list(profile.get("requested_artists", [])),
        energy_min=profile.get("energy_min"),
        lanes=list(profile.get("lanes", [])), popularity=popularity,
    )
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "summary": _station_summary(profile, row["description"] or ""),
        "suggested_name": suggested_name,
        "name_warning": _name_looks_like_instruction(row["name"]),
        "seed_type": row["seed_type"],
        "discovery": int(row["discovery"]),
        "work_safe": row["work_safe"],
        "families": [family_label(f) for f in profile.get("families", [])],
        "moods": profile.get("moods", []),
        "exclude_families": [family_label(f) for f in profile.get("exclude_families", [])],
        "exclude_artists": profile.get("exclude_artists", []),
        "year_min": profile.get("year_min"),
        "year_max": profile.get("year_max"),
        "year_ranges": profile.get("year_ranges", []),
        "subgenres": profile.get("subgenres", []),
        "artists": profile.get("artists", []),
        "fallback": bool(profile.get("fallback")),
        "related_count": len(profile.get("related_artists", [])),
        "holiday_allowed": bool(profile.get("holiday_allowed")),
        "energy_min": profile.get("energy_min"),
        "energy_max": profile.get("energy_max"),
        "familiarity": profile.get("familiarity", 0),
        "ephemeral": bool(profile.get("ephemeral")),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _profile_filter_contradictions(profile: dict) -> list[str]:
    warnings: list[str] = []
    excluded = set(profile.get("exclude_families") or [])
    required = set(profile.get("families") or []) & excluded
    if required:
        warnings.append(
            "Station requires and excludes: "
            + ", ".join(family_label(f) for f in sorted(required))
        )
    for term in profile.get("subgenres", []):
        conflicts = _subgenre_families(term) & excluded
        if conflicts:
            warnings.append(
                f"Subgenre “{term}” requires excluded genre(s): "
                + ", ".join(family_label(f) for f in sorted(conflicts))
            )
    return warnings


def _count_profile_tracks(
    conn: sqlite3.Connection,
    profile: dict,
    *,
    discovery: int,
    work_safe: str,
    recent_ids: Iterable[int] = (),
    require_chart: bool = True,
) -> int:
    clauses, params = _base_clauses(
        profile=profile, discovery=discovery, work_safe=work_safe,
        recent_ids=recent_ids, require_chart=require_chart,
    )
    return int(conn.execute(
        "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses),
        params,
    ).fetchone()[0])


def _count_seed_tracks(
    conn: sqlite3.Connection,
    profile: dict,
    *,
    discovery: int,
    work_safe: str,
    require_chart: bool = False,
) -> int:
    seeds = list(profile.get("artists") or [])
    if not seeds:
        return 0
    clauses, params = _base_clauses(
        profile=profile, discovery=discovery, work_safe=work_safe,
        recent_ids=(), require_chart=require_chart,
    )
    clauses.append(f"t.artist COLLATE NOCASE IN ({_in_clause(seeds)})")
    params.extend(seeds)
    return int(conn.execute(
        "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses),
        params,
    ).fetchone()[0])


def station_diagnostics(conn: sqlite3.Connection, row) -> dict:
    """Explain whether a saved station can currently fill a queue."""
    profile = _load_profile(row)
    discovery = int(row["discovery"])
    work_safe = row["work_safe"]
    recent = [
        int(item["track_id"])
        for item in conn.execute(
            "SELECT track_id FROM play_history WHERE station_id=? "
            "ORDER BY id DESC LIMIT ?",
            (int(row["id"]), MAX_HISTORY),
        ).fetchall()
    ]
    eligible = _count_profile_tracks(
        conn, profile, discovery=discovery, work_safe=work_safe,
    )
    eligible_after_history = _count_profile_tracks(
        conn, profile, discovery=discovery, work_safe=work_safe,
        recent_ids=recent,
    )
    eligible_no_chart = _count_profile_tracks(
        conn, profile, discovery=discovery, work_safe=work_safe,
        require_chart=False,
    )
    eligible_off = _count_profile_tracks(
        conn, profile, discovery=discovery, work_safe="off",
    )
    eligible_off_no_chart = _count_profile_tracks(
        conn, profile, discovery=discovery, work_safe="off",
        require_chart=False,
    )
    warnings = list(dict.fromkeys([
        *(profile.get("filter_warnings") or []),
        *_profile_filter_contradictions(profile),
    ]))

    seed_artists = list(profile.get("artists") or [])
    seed_total = 0
    seed_eligible = 0
    seed_eligible_with_chart = 0
    seed_eligible_off = 0
    seed_status = "not_applicable"
    seed_message = None
    if seed_artists:
        placeholders = _in_clause(seed_artists)
        seed_total = int(conn.execute(
            "SELECT count(*) FROM tracks WHERE available=1 "
            f"AND artist COLLATE NOCASE IN ({placeholders})",
            seed_artists,
        ).fetchone()[0])
        seed_eligible = _count_seed_tracks(
            conn, profile, discovery=discovery, work_safe=work_safe,
            require_chart=False,
        )
        seed_eligible_with_chart = _count_seed_tracks(
            conn, profile, discovery=discovery, work_safe=work_safe,
            require_chart=True,
        )
        seed_eligible_off = _count_seed_tracks(
            conn, profile, discovery=discovery, work_safe="off",
            require_chart=False,
        )
        if seed_total == 0:
            seed_status = "not_in_library"
            seed_message = (
                f"Seed artist {', '.join(seed_artists)} has no available tracks."
            )
        elif seed_eligible == 0:
            seed_status = "unavailable"
            if seed_eligible_off > 0 and work_safe != "off":
                seed_status = "work_safe_blocked"
                seed_message = (
                    f"Seed artist {', '.join(seed_artists)} has "
                    f"{seed_eligible_off} track(s), but none are verified safe "
                    "under the current Work Safe policy."
                )
            else:
                seed_message = (
                    f"Seed artist {', '.join(seed_artists)} is blocked by the "
                    "station's exclusions or other hard filters."
                )
        else:
            seed_status = "available"
            seed_message = (
                f"Seed artist {', '.join(seed_artists)}: "
                f"{seed_eligible} eligible track(s)."
            )

    reasons: list[str] = list(warnings)
    status = "ok"
    if warnings:
        status = "contradictory_filters"
    if eligible == 0:
        if work_safe != "off" and eligible_off_no_chart > 0:
            status = "work_safe_excludes_all"
            reasons.append(
                f"No tracks are eligible under Work Safe "
                f"({work_safe}); {eligible_off_no_chart} match with Work Safe off."
            )
        elif eligible_no_chart > 0:
            status = "chart_evidence_excludes_all"
            reasons.append(
                "No tracks have the required chart evidence; "
                f"{eligible_no_chart} match without it."
            )
        else:
            status = "no_eligible_tracks"
            reasons.append(
                "No available tracks match the saved station filters."
            )
    elif eligible_after_history == 0:
        status = "recent_history_exhaustion"
        reasons.append(
            "All eligible tracks are in recent rotation; the station will "
            "reuse them as history rotates."
        )
    if seed_artists and seed_eligible == 0 and status == "ok":
        status = "seed_artist_unavailable"
    if seed_message and seed_status in {"unavailable", "work_safe_blocked",
                                         "not_in_library"}:
        reasons.append(seed_message)
    if not reasons:
        reasons.append(f"{eligible} eligible track(s); {eligible_after_history} after recent history.")
    return {
        "status": status,
        "message": " ".join(dict.fromkeys(reasons)),
        "eligible": eligible,
        "eligible_after_history": eligible_after_history,
        "recently_excluded": max(0, eligible - eligible_after_history),
        "eligible_without_chart_gate": eligible_no_chart,
        "eligible_with_work_safe_off": eligible_off,
        "filter_warnings": warnings,
        "seed": {
            "artists": seed_artists,
            "status": seed_status,
            "message": seed_message,
            "total": seed_total,
            "eligible": seed_eligible,
            "eligible_with_chart": seed_eligible_with_chart,
            "eligible_with_work_safe_off": seed_eligible_off,
        } if seed_artists else None,
    }


def station_payload(conn: sqlite3.Connection, row, *, include_safety: bool = False) -> dict:
    if row is None:
        return {}
    profile = _load_profile(row)
    payload = {
        **station_brief(row),
        "artists": profile.get("artists", []),
        "genres": [family_label(f) for f in profile.get("families", [])],
        "related_artists": profile.get("related_artists", []),
        "related_detail": profile.get("related_detail", []),
        "lanes": profile.get("lanes", []),
        "adjacent_families": profile.get("adjacent_families", {}),
        "exclude_families": [family_label(f) for f in profile.get("exclude_families", [])],
        "exclude_artists": profile.get("exclude_artists", []),
        "reincluded_families": profile.get("reincluded_families", []),
        "filter_warnings": profile.get("filter_warnings", []),
        "applied_changes": profile.get("applied_changes", []),
        "exclude_years": profile.get("exclude_year_ranges", []),
        "energy_min": profile.get("energy_min"),
        "energy_max": profile.get("energy_max"),
        "familiarity": profile.get("familiarity", 0),
        "popularity": _profile_popularity(profile, row["description"] or ""),
        "knowledge": profile.get("knowledge", {}),
        "original_description": profile.get("original_description") or row["description"],
        "refinement_history": profile.get("refinement_history", []),
        "intent": profile.get("intent", {}),
        "criteria": {
            "artists": profile.get("artists", []),
            "requested_artists": profile.get("requested_artists", []),
            "unmatched_artists": profile.get("unmatched_artists", []),
            "enrichment_only_artists": profile.get("enrichment_only_artists", []),
            "artist_status": profile.get("artist_status", {}),
            "related_artists": profile.get("related_artists", []),
            "genres": [family_label(f) for f in profile.get("families", [])],
            "lanes": profile.get("lanes", []),
            "moods": profile.get("moods", []),
            "year_ranges": profile.get("year_ranges", []),
            "exclude_genres": [family_label(f) for f in profile.get("exclude_families", [])],
            "exclude_artists": profile.get("exclude_artists", []),
            "exclude_years": profile.get("exclude_year_ranges", []),
            "energy_min": profile.get("energy_min"),
            "energy_max": profile.get("energy_max"),
            "popularity": _profile_popularity(profile, row["description"] or ""),
            "knowledge": profile.get("knowledge", {}),
            "discovery": int(row["discovery"]),
            "work_safe": row["work_safe"],
            "holiday_allowed": bool(profile.get("holiday_allowed")),
        },
        "ephemeral": bool(profile.get("ephemeral")),
        "safety_policy_label": POLICY_LABELS.get(row["work_safe"], row["work_safe"]),
        "diagnostics": station_diagnostics(conn, row),
    }
    if include_safety:
        payload["safety"] = station_safety(conn, row)
    return payload


def list_stations(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM stations ORDER BY updated_at DESC, id DESC").fetchall()
    # Genre-tab "Play genre" uses a hidden transient station so starting a
    # genre does not add or edit the listener's saved stations.
    out: list[dict] = []
    for row in rows:
        if _load_profile(row).get("ephemeral"):
            continue
        brief = station_brief(row)
        if brief is not None:
            out.append(brief)
    return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _decade_base(token: str) -> int | None:
    token = token.strip().lower()
    match = re.fullmatch(r"(?:(19|20))?(\d0)s", token)
    if not match:
        return None
    century, tens = match.groups()
    if century:
        return int(century) * 100 + int(tens)
    tens_i = int(tens)
    return 1900 + tens_i if tens_i >= 30 else 2000 + tens_i


def _era_ranges(text: str) -> list[list[int]]:
    """Parse one or more eras into inclusive [start, end] ranges.

    Supports 1950s–2020s, 50s/70s forms, 1970-1985, "between 1970 and 1985",
    and "early/mid/late" decade qualifiers. Multiple decades are preserved as
    separate ranges so "70s and 90s" does not silently include the 80s.
    """
    norm = normalize_text(text)
    if not norm:
        return []
    ranges: list[list[int]] = []

    # Four-digit ranges first: 1970-1985, 1970 through 1985, between 1970 and 1985.
    for match in re.finditer(
        r"\b(19\d{2}|20\d{2})\s*(?:-|to|through|and)?\s*(19\d{2}|20\d{2})\b", norm
    ):
        start, end = int(match.group(1)), int(match.group(2))
        if start <= end:
            ranges.append([start, end])

    # Decade phrases with an explicit connector: "1950s through 2000s" must
    # include the intervening decades, not just the two endpoint decades.
    for match in re.finditer(
        r"\b(19\d0|20\d0|\d0)s\s*(?:to|through|until)\s*(19\d0|20\d0|\d0)s\b",
        norm,
    ):
        first = _decade_base(match.group(1) + "s")
        last = _decade_base(match.group(2) + "s")
        if first is not None and last is not None and first <= last:
            ranges.append([first, last + 9])

    # Decade tokens, including the 4-digit "1950s" form. Avoid re-reading a
    # decade inside a range already handled above.
    covered = [(a, b) for a, b in ranges]
    for match in re.finditer(r"\b(19\d0|20\d0|\d0)s\b", norm):
        token = match.group(0)
        # Skip tokens already inside a four-digit range expression.
        if any(a <= int(token[:4]) <= b for a, b in covered if len(token) > 3):
            continue
        base = _decade_base(token)
        if base is None:
            continue
        before = norm[max(0, match.start() - 14):match.start()]
        if re.search(r"\bearly\s*$", before):
            ranges.append([base, base + 4])
        elif re.search(r"\bmid\s*$", before):
            ranges.append([base + 3, base + 6])
        elif re.search(r"\blate\s*$", before):
            ranges.append([base + 6, base + 9])
        else:
            ranges.append([base, base + 9])

    # A bare year is a one-year era.
    if not ranges:
        for match in re.finditer(r"\b(19\d{2}|20\d{2})\b", norm):
            year = int(match.group(1))
            ranges.append([year, year])

    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        # Keep separately requested adjacent decades distinct (70s + 80s + 90s),
        # not a single 1970–1999 block. Ranges that overlap still merge.
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _era(text: str) -> tuple[int | None, int | None]:
    ranges = _era_ranges(text)
    if not ranges:
        return None, None
    return ranges[0][0], ranges[-1][1]


def _merge_ranges(*groups: Iterable[Iterable[int]]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for group in groups:
        for raw in group or []:
            try:
                start, end = int(raw[0]), int(raw[1])
            except (TypeError, ValueError, IndexError):
                continue
            if start <= end:
                ranges.append([start, end])
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _subtract_ranges(ranges: Iterable[Iterable[int]],
                     removals: Iterable[Iterable[int]]) -> list[list[int]]:
    result = [list(map(int, item)) for item in ranges]
    for raw in removals or []:
        try:
            cut_start, cut_end = int(raw[0]), int(raw[1])
        except (TypeError, ValueError, IndexError):
            continue
        next_result: list[list[int]] = []
        for start, end in result:
            if cut_end < start or cut_start > end:
                next_result.append([start, end])
                continue
            if start < cut_start:
                next_result.append([start, cut_start - 1])
            if cut_end < end:
                next_result.append([cut_end + 1, end])
        result = next_result
    return result


_NEGATIVE_RE = r"\b(?:no|without|avoid|exclude|except|minus|not|less|fewer|remove|drop)\s+([a-z0-9 &-]{2,80})"

# Affirmative re-inclusion. These phrases remove an existing exclusion; they
# are not requests to gate the station on a subgenre. For example,
# "Hip-hop is ok" means "stop excluding hip-hop", not "only play hip-hop".
_REINCLUDE_RE = re.compile(
    r"\b(?:include|allow|permit|restore|bring back|add back|re-?include)\s+"
    r"([a-z0-9 &-]{2,80})"
    r"|\b([a-z0-9 &-]{2,80}?)\s+(?:is|are)\s+"
    r"(?:ok|okay|fine|allowed|permitted|acceptable)\b"
    r"|\b(?:do not|don t|no longer)\s+(?:exclude|ban|block)\s+"
    r"([a-z0-9 &-]{2,80})"
)
_ONLY_EXCLUSION_RE = re.compile(
    r"\bonly\s+(?:exclude|no|without|avoid|remove|drop)\b"
    r"|\b(?:exclude|remove|drop)\s+only\b"
)


def _negative_phrases(text: str) -> list[str]:
    norm = normalize_text(text)
    return [
        match.group(1).strip()
        for match in re.finditer(_NEGATIVE_RE, norm)
    ]


def _reincluded_phrases(text: str) -> list[str]:
    norm = normalize_text(text)
    phrases: list[str] = []
    for match in _REINCLUDE_RE.finditer(norm):
        phrase = next((group for group in match.groups() if group), "").strip()
        if phrase:
            phrases.append(phrase)
    return phrases


def _reincluded_families(
    text: str, conn: sqlite3.Connection | None = None,
) -> list[str]:
    """Families the listener explicitly restored after an exclusion."""
    families: list[str] = []
    for phrase in _reincluded_phrases(text):
        cleaned = phrase
        if conn is not None:
            for artist in _find_artists(conn, phrase):
                cleaned = re.sub(
                    rf"\b{re.escape(normalize_text(artist))}\b", " ", cleaned
                )
        for family in detect_families(cleaned):
            if family not in families:
                families.append(family)
    return families


def _replace_exclusions(text: str) -> bool:
    return bool(_ONLY_EXCLUSION_RE.search(normalize_text(text)))


_ONLY_EXCLUSION_SCOPE_RE = re.compile(
    r"\bonly\s+(?:exclude|no|without|avoid|remove|drop)\b\s*(.*)$"
)


def _only_exclusion_terms(
    conn: sqlite3.Connection, text: str,
) -> tuple[list[str], list[str], list[list[int]]]:
    """Parse the comma/and list after an explicit "only exclude" command."""
    norm = normalize_text(text)
    match = _ONLY_EXCLUSION_SCOPE_RE.search(norm)
    if match is None:
        return [], [], []
    tail = match.group(1)
    families: list[str] = []
    artists: list[str] = []
    ranges: list[list[int]] = []
    for part in re.split(r",|\band\b|&", tail):
        part = part.strip()
        if not part:
            continue
        for artist in _find_artists(conn, part):
            if artist.lower() not in {value.lower() for value in artists}:
                artists.append(artist)
        cleaned = part
        for artist in artists:
            cleaned = re.sub(
                rf"\b{re.escape(normalize_text(artist))}\b", " ", cleaned
            )
        for family in detect_families(cleaned):
            if family not in families:
                families.append(family)
        ranges.extend(_era_ranges(part))
    return families, artists, _merge_ranges(ranges)


def _subgenre_families(term: str) -> set[str]:
    try:
        return set(detect_families(term))
    except Exception:
        return set()


def _normalize_profile_filters(
    conn: sqlite3.Connection, profile: dict,
) -> tuple[dict, list[str]]:
    """Remove impossible saved filters and return human-readable notices.

    Family exclusions are authoritative. A profile may not require and exclude
    the same family, and a subgenre gate may not require a family that is
    excluded. This is a final safety net after parsing/refinement so old or
    hand-authored profiles cannot silently exhaust a station.
    """
    warnings = list(profile.get("filter_warnings") or [])
    excluded = set(profile.get("exclude_families") or [])
    if excluded:
        removed_families = [
            family for family in profile.get("families", []) if family in excluded
        ]
        if removed_families:
            warnings.append(
                "Removed excluded genre from station identity: "
                + ", ".join(family_label(f) for f in removed_families)
            )
        profile["families"] = [
            family for family in profile.get("families", [])
            if family not in excluded
        ]
        weights = dict(profile.get("family_weights") or {})
        for family in excluded:
            weights.pop(family, None)
        profile["family_weights"] = weights
        profile["explicit_genres"] = [
            family for family in profile.get("explicit_genres", [])
            if family not in excluded
        ]
        adjacent = dict(profile.get("adjacent_families") or {})
        for family in excluded:
            adjacent.pop(family, None)
        profile["adjacent_families"] = adjacent

    kept_subgenres: list[str] = []
    for term in profile.get("subgenres", []):
        families = _subgenre_families(term)
        if families & excluded:
            warnings.append(
                f"Removed “{term}” subgenre gate because "
                + ", ".join(family_label(f) for f in sorted(families & excluded))
                + " is excluded"
            )
            continue
        kept_subgenres.append(term)
    profile["subgenres"] = kept_subgenres
    profile["subgenre_matches"] = _subgenre_count(conn, kept_subgenres)
    profile["subgenre_gated"] = bool(
        kept_subgenres and profile["subgenre_matches"] >= 4
    )
    profile["genres"] = [
        family_label(f) for f in profile.get("families", [])
    ]
    profile["fallback"] = not profile.get("families") and not profile.get("artists")
    warnings = list(dict.fromkeys(warnings))
    profile["filter_warnings"] = warnings
    intent = profile.get("intent")
    if isinstance(intent, dict):
        intent["exclude_families"] = profile.get("exclude_families", [])
        intent["subgenres"] = profile.get("subgenres", [])
        intent["genres"] = profile["genres"]
    return profile, warnings


def _softened_families(text: str, conn: sqlite3.Connection | None = None) -> list[str]:
    """Families the listener asked to reduce rather than remove outright."""
    norm = normalize_text(text)
    families: list[str] = []
    for match in re.finditer(
        r"\b(?:less|fewer|not too|reduce|tone down)\s+([a-z0-9 &-]{2,80})", norm
    ):
        phrase = match.group(1)
        if conn is not None:
            for artist in _find_artists(conn, phrase):
                phrase = re.sub(rf"\b{re.escape(normalize_text(artist))}\b", " ", phrase)
        for family in detect_families(phrase):
            if family not in families:
                families.append(family)
    return families


def _artist_statuses(
    conn: sqlite3.Connection, requested: Iterable[str],
) -> tuple[list[str], list[str], dict[str, str]]:
    """Resolve requested names against playable library and cached enrichment.

    This distinction matters: a name can be recognized from enrichment while
    still having no playable tracks, or it can be entirely absent from DJ-T.
    """
    names = [name.strip() for name in requested if name and name.strip()]
    if not names:
        return [], [], {}
    library: dict[str, str] = {}
    for row in conn.execute(
        """SELECT artist, count(*) AS n FROM tracks
           WHERE available=1 AND artist IS NOT NULL AND trim(artist) <> ''
           GROUP BY artist ORDER BY n DESC"""
    ).fetchall():
        key = normalize_text(row["artist"])
        if key and key not in library:
            library[key] = row["artist"]
    enriched: dict[str, str] = {}
    for row in conn.execute(
        "SELECT artist_name FROM artist_enrichment WHERE trim(artist_name) <> ''"
    ).fetchall():
        key = normalize_text(row["artist_name"])
        if key and key not in enriched:
            enriched[key] = row["artist_name"]

    matched: list[str] = []
    enrichment_only: list[str] = []
    statuses: dict[str, str] = {}
    for name in names:
        key = normalize_text(name)
        if key in library:
            canonical = library[key]
            statuses[name] = "library"
            if canonical.lower() not in {value.lower() for value in matched}:
                matched.append(canonical)
        elif key in enriched:
            statuses[name] = "enrichment_only"
            if name.lower() not in {value.lower() for value in enrichment_only}:
                enrichment_only.append(name)
        else:
            statuses[name] = "not_in_library"
    unmatched = [name for name in names if statuses.get(name) == "not_in_library"]
    return matched, enrichment_only + unmatched, statuses


def _requested_artist_names(text: str) -> list[str]:
    """Extract explicit artist references after like/similar-to phrases.

    These names are intent evidence even when they do not resolve to a playable
    local artist. Genre/era phrases are not treated as artist names.
    """
    raw = text or ""
    found: list[str] = []
    for match in re.finditer(
        r"\b(?:like|similar to|sounds like|in the vein of|bands such as|"
        r"artists such as)\s+([^.;]+)",
        raw, flags=re.IGNORECASE,
    ):
        phrase = match.group(1)
        # Keep the split in one place; "Alice in Chains" must not split on "in".
        parts = re.split(
            r"\s+(?:and|&|plus)\s+|[,;]", phrase, flags=re.IGNORECASE,
        )
        for part in parts:
            name = re.sub(r"\s+", " ", part).strip(" .-–—")
            name = re.sub(r"^(?:and|&|plus)\s+", "", name, flags=re.IGNORECASE)
            if len(name) < 2 or len(name) > 80:
                continue
            if normalize_text(name) in {"music", "bands", "artists", "something"}:
                continue
            if _era_ranges(name):
                continue
            tokens = [token for token in normalize_text(name).split() if token]
            if tokens and all(token in _GENERIC_ARTIST_WORDS for token in tokens):
                continue
            if name.lower() not in {item.lower() for item in found}:
                found.append(name)
    return found


def _find_artists(conn: sqlite3.Connection, text: str) -> list[str]:
    norm = normalize_text(text)
    if not norm:
        return []
    rows = conn.execute(
        "SELECT DISTINCT artist FROM tracks WHERE available=1 "
        "AND artist IS NOT NULL AND trim(artist) <> '' "
        "UNION SELECT artist_name FROM artist_enrichment "
        "WHERE status IN ('enriched','reviewed') AND trim(artist_name) <> ''"
    ).fetchall()
    candidates: list[tuple[str, str]] = []
    for row in rows:
        artist = row["artist"]
        artist_norm = normalize_text(artist)
        if len(artist_norm) < 2 or artist_norm in _COMMON_WORDS:
            continue
        candidates.append((artist, artist_norm))
    candidates.sort(key=lambda item: (-len(item[1]), item[1]))

    matched: list[tuple[int, int, str]] = []
    for artist, artist_norm in candidates:
        pattern = rf"(?<![a-z0-9]){re.escape(artist_norm)}(?![a-z0-9])"
        for match in re.finditer(pattern, norm):
            start, end = match.span()
            if any(not (end <= s or start >= e) for s, e, _ in matched):
                continue
            matched.append((start, end, artist))
            break
    matched.sort()
    return [artist for _start, _end, artist in matched]


def _positive_text(text: str) -> str:
    """Remove negative clauses before extracting positive intent.

    This prevents "rock no 80s" from becoming both an 80s filter and an 80s
    exclusion, and keeps "without <artist>" out of the positive artist list.
    """
    return re.sub(
        r"\b(?:no|without|avoid|exclude|except|minus|not|less|fewer|remove|drop)\s+[a-z0-9 &-]{2,80}",
        " ", text or "", flags=re.IGNORECASE,
    )


def _negatives(text: str, conn: sqlite3.Connection | None = None) -> list[str]:
    excluded: list[str] = []
    for phrase in _negative_phrases(text):
        cleaned = phrase
        if conn is not None:
            # "without Beta Rock" excludes an artist, not the entire rock
            # family just because the artist name contains the word "Rock".
            for artist in _find_artists(conn, phrase):
                cleaned = re.sub(
                    rf"\b{re.escape(normalize_text(artist))}\b", " ", cleaned
                )
        for family in detect_families(cleaned):
            if family not in excluded:
                excluded.append(family)
    return excluded


def _negated_artists(conn: sqlite3.Connection, text: str) -> list[str]:
    excluded: list[str] = []
    for phrase in _negative_phrases(text):
        for name in _find_artists(conn, phrase):
            if name.lower() not in {n.lower() for n in excluded}:
                excluded.append(name)
    return excluded


def _negated_years(text: str) -> list[list[int]]:
    ranges: list[list[int]] = []
    for phrase in _negative_phrases(text):
        ranges.extend(_era_ranges(phrase))
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _holiday_requested(text: str) -> bool:
    norm = normalize_text(text)
    return bool(re.search(
        r"\b(?:christmas|xmas|holiday|holidays|festive|chanukah|hanukkah|new year)\b",
        norm,
    ))


def _surprise_requested(text: str | None) -> bool:
    norm = normalize_text(text)
    return bool(re.search(
        r"\b(?:surprise me|surprise|melt my face|face melting|blow my mind)\b", norm
    ))


def _subgenre_terms(text: str) -> list[str]:
    """Specific multi-word genre phrases explicitly requested in the text."""
    norm = normalize_text(text)
    found: list[tuple[int, str]] = []
    for synonyms in FAMILY_SYNONYMS.values():
        for synonym in synonyms:
            if " " not in synonym:
                continue
            if re.search(rf"\b{re.escape(synonym)}\b", norm):
                found.append((len(synonym), synonym))
    found.sort(key=lambda item: (-item[0], item[1]))
    result: list[str] = []
    for _length, term in found:
        if term not in result and not any(term in existing for existing in result):
            result.append(term)
    return result


def _subgenre_count(conn: sqlite3.Connection, terms: list[str]) -> int:
    if not terms:
        return 0
    clauses = []
    params: list[str] = []
    for term in terms:
        clauses.append("(lower(COALESCE(genre,'')) LIKE ? OR lower(COALESCE(subgenre,'')) LIKE ?)")
        params.extend([f"%{term}%", f"%{term}%"])
    return int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND (" + " OR ".join(clauses) + ")",
        params,
    ).fetchone()[0])


_MODERN_ERA_RE = re.compile(
    r"\b(?:modern|current|contemporary|today'?s|newer|recent)\b", re.IGNORECASE,
)
_LANE_SPLIT_RE = re.compile(
    r"\s+(?:with|plus|alongside|featuring)\s+|\s+&\s+|\s*\+\s*",
    re.IGNORECASE,
)
_LANE_CONDITIONAL_RE = re.compile(r"\band\b|,", re.IGNORECASE)


def _modern_era_hint(text: str) -> bool:
    return bool(_MODERN_ERA_RE.search(normalize_text(text)))


def _clean_lane_phrase(text: str) -> str:
    text = re.sub(
        r"^\s*(?:some|a little|a bit of|a touch of)\s+", "", text or "",
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\s+(?:mixed in|thrown in|in the mix)\s*$", "", text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"^\s*(?:and|&|plus)\s+", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip(" ,.;")


def _split_lane_conditional(text: str) -> list[str]:
    """Split a lane where a connector introduces a distinct style/era.

    A plain "90s pop and rock" is one lane (both styles share the 90s). A
    connector before an era ("80s metal and 90s alternative") or a specific
    multi-word subgenre ("90s pop and blues rock") starts a new lane.
    """
    text = _clean_lane_phrase(text)
    if not text:
        return []
    for match in _LANE_CONDITIONAL_RE.finditer(text):
        left = _clean_lane_phrase(text[:match.start()])
        right = _clean_lane_phrase(text[match.end():])
        if not left or not right or not detect_families(left):
            continue
        if _era_ranges(right) or _modern_era_hint(right) or _subgenre_terms(right):
            return [
                *_split_lane_conditional(left),
                *_split_lane_conditional(right),
            ]
    return [text]


def _lane_groups(text: str) -> list[str]:
    """Split a natural-language request into independently constrained lanes."""
    raw = (text or "").strip()
    if not raw:
        return []
    groups: list[str] = []
    for part in _LANE_SPLIT_RE.split(raw):
        part = _clean_lane_phrase(part)
        if not part:
            continue
        for group in _split_lane_conditional(part):
            if group and group.lower() not in {g.lower() for g in groups}:
                groups.append(group)
    return groups


def _lane_style_label(phrase: str, families: list[str], subgenres: list[str]) -> str:
    if subgenres:
        raw = subgenres[0]
        return " ".join(
            word if re.fullmatch(r"\d+\w*", word) else word[:1].upper() + word[1:]
            for word in raw.split()
        )
    labels = [family_label(family) for family in families]
    return " & ".join(labels)


def _lane_spec(conn: sqlite3.Connection, phrase: str) -> dict | None:
    families = list(dict.fromkeys(detect_families(phrase)))
    subgenres = _subgenre_terms(phrase)
    if not families and subgenres:
        families = list(dict.fromkeys(detect_families(" ".join(subgenres))))
    if not families and not subgenres:
        return None
    year_ranges = _era_ranges(phrase)
    if not year_ranges and _modern_era_hint(phrase):
        # "Modern" is intentionally a broad current-era lane, not a single
        # catalog year. The current year is absent from test fixtures, so use a
        # wide upper bound while preserving the 2000s start.
        year_ranges = [[2000, datetime.now(timezone.utc).year]]
    subgenre_count = _subgenre_count(conn, subgenres)
    subgenre_gated = bool(subgenres and subgenre_count >= 4)
    degraded = bool(subgenres and not subgenre_gated)
    style = _lane_style_label(phrase, families, subgenres)
    era = _join_labels(_era_labels(year_ranges))
    label = f"{era} {style}".strip() if era else style
    return {
        "label": label,
        "families": families,
        "subgenres": subgenres,
        "subgenre_gated": subgenre_gated,
        "subgenre_matches": subgenre_count,
        "year_ranges": year_ranges,
        "year_min": year_ranges[0][0] if year_ranges else None,
        "year_max": year_ranges[-1][1] if year_ranges else None,
        "match_count": 0,
        "limited": False,
        "degraded": degraded,
        "degraded_reason": (
            "specific genre is unavailable; using compatible family tracks"
            if degraded else None
        ),
    }


def _lane_specs(conn: sqlite3.Connection, text: str) -> list[dict]:
    specs = [
        spec for phrase in _lane_groups(text)
        if (spec := _lane_spec(conn, phrase)) is not None
    ]
    return specs if len(specs) >= 2 else []


def _lane_profile(profile: dict, lane: dict) -> dict:
    families = [f for f in lane.get("families", []) if f not in profile.get("exclude_families", [])]
    adjacent = adjacent_families(
        families, threshold=0.45, limit=12,
        exclude=set(profile.get("exclude_families", [])),
    ) if families else {}
    adjacent = {
        family: weight for family, weight in adjacent.items()
        if any(same_identity(family, core) for core in families)
    } if adjacent else {}
    lane_profile = dict(profile)
    lane_profile.update({
        "lanes": [],
        "artists": [],
        "requested_artists": [],
        "related_artists": [],
        "related_detail": [],
        "families": families,
        "explicit_genres": list(families),
        "family_weights": {family: 1.0 for family in families},
        "adjacent_families": adjacent,
        "subgenres": list(lane.get("subgenres", [])),
        "subgenre_gated": bool(lane.get("subgenre_gated")),
        "year_ranges": list(lane.get("year_ranges", [])),
        "year_min": lane.get("year_min"),
        "year_max": lane.get("year_max"),
        "mood_only": False,
        "fallback": False,
        "lane_gate": True,
    })
    return lane_profile


def _lane_family_sql(profile: dict, lane: dict, discovery: int,
                     excluded_families: list[str]) -> tuple[str, list] | None:
    """SQL for one lane's style, specific-genre and era gates (no universals)."""
    lane_profile = _lane_profile(profile, lane)
    core, adjacent = _level_families(lane_profile, discovery)
    allowed = [f for f in core + list(adjacent) if f not in excluded_families]
    if not allowed and not lane.get("subgenres"):
        return None
    params: list = []
    gates: list[str] = []
    if allowed:
        # Mixed lanes require the track's primary identity to belong to the
        # lane. Secondary tags alone can otherwise import jazz/pop tracks into
        # a lane that merely mentions blues or rock.
        gates.append(f"(t.genre_family IN ({_in_clause(allowed)}))")
        params.extend(allowed)
    if lane.get("subgenre_gated") and lane.get("subgenres"):
        sub_clauses = []
        for term in lane["subgenres"]:
            sub_clauses.append(
                "(lower(COALESCE(t.genre,'')) LIKE ? OR lower(COALESCE(t.subgenre,'')) LIKE ?)"
            )
            params.extend([f"%{term}%", f"%{term}%"])
        gates.append("(" + " OR ".join(sub_clauses) + ")")
    ranges = list(lane.get("year_ranges", []))
    if not ranges and lane.get("year_min") is not None and lane.get("year_max") is not None:
        ranges = [[int(lane["year_min"]), int(lane["year_max"])]]
    if ranges:
        expansion = {0: 0, 1: 3, 2: 5, 3: 10}.get(discovery, 0)
        year_clauses = []
        for start_year, end_year in ranges:
            year_clauses.append("t.year BETWEEN ? AND ?")
            params.extend([int(start_year) - expansion, int(end_year) + expansion])
        gates.append("(" + " OR ".join(year_clauses) + ")")
    if not gates:
        return None
    return "(" + " AND ".join(gates) + ")", params


def _annotate_lane_counts(conn: sqlite3.Connection, profile: dict, discovery: int,
                          work_safe: str) -> None:
    for lane in profile.get("lanes", []):
        def count() -> int:
            lane_profile = _lane_profile(profile, lane)
            clauses, params = _base_clauses(
                profile=lane_profile, discovery=discovery,
                work_safe=work_safe, recent_ids=(),
            )
            return int(conn.execute(
                "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses), params,
            ).fetchone()[0])
        matches = count()
        if matches < MIN_LANE_TRACKS and lane.get("subgenre_gated"):
            # Keep the lane usable instead of silently exhausting the station.
            # Broaden only the specific-genre gate; family, era, safety and all
            # universal exclusions remain hard.
            lane["subgenre_gated"] = False
            lane["degraded"] = True
            matches = count()
        lane["match_count"] = matches
        lane["limited"] = bool(matches < MIN_LANE_TRACKS)


def _apply_research(conn: sqlite3.Connection, profile: dict) -> None:
    """Attach chart evidence and compute the request-specific eligible pool."""
    knowledge.attach_chart_evidence(conn, profile)
    spec = profile.get("knowledge") or {}
    if not spec.get("require_verified"):
        return
    try:
        clauses, params = _base_clauses(
            profile=profile,
            discovery=int((profile.get("parsed_with") or {}).get("discovery", 0)),
            work_safe=(profile.get("parsed_with") or {}).get("work_safe", "off"),
            recent_ids=(),
        )
        available = int(conn.execute(
            "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses), params,
        ).fetchone()[0])
    except Exception:
        logger.exception("knowledge_available_count_failed")
        available = 0
    if available == 0 and spec.get("source") != knowledge.DEFAULT_SOURCE:
        requested = spec.get("label") or spec.get("source")
        meta = knowledge.CHART_SOURCES[knowledge.DEFAULT_SOURCE]
        spec.update({
            "source": knowledge.DEFAULT_SOURCE,
            "chart": meta["chart"],
            "evidence_type": meta["evidence_type"],
            "label": meta["label"],
            "fallback": True,
            "note": (
                f"{requested} evidence has no eligible local matches for this "
                "request; using Billboard Hot 100 fallback."
            ),
        })
        try:
            stats = knowledge.source_stats(conn, knowledge.DEFAULT_SOURCE)
            spec.update({
                "records": stats["records"],
                "matched_entries": stats["matched_entries"],
                "matched_tracks": stats["matched_tracks"],
            })
            popularity = profile.get("popularity")
            if isinstance(popularity, dict):
                popularity["evidence_source"] = knowledge.DEFAULT_SOURCE
                popularity["catalog_supported"] = bool(stats["matched_tracks"])
        except Exception:
            logger.exception("knowledge_fallback_stats_failed")
        try:
            clauses, params = _base_clauses(
                profile=profile,
                discovery=int((profile.get("parsed_with") or {}).get("discovery", 0)),
                work_safe=(profile.get("parsed_with") or {}).get("work_safe", "off"),
                recent_ids=(),
            )
            available = int(conn.execute(
                "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses), params,
            ).fetchone()[0])
        except Exception:
            logger.exception("knowledge_fallback_count_failed")
    spec["available_tracks"] = available
    spec["limited"] = bool(available < 10)


def attach_research_profiles(conn: sqlite3.Connection) -> int:
    """Upgrade existing popularity-hit stations to verified chart evidence.

    This is deliberately limited to stations whose intent is already a hit
    request. It never renames a station and never touches queues.
    """
    changed = 0
    for row in conn.execute("SELECT * FROM stations ORDER BY id").fetchall():
        profile = _load_profile(row)
        popularity = _profile_popularity(profile, row["description"] or "")
        if not popularity or popularity.get("kind") != "hits":
            continue
        current = profile.get("knowledge") or {}
        if current.get("require_verified") and int(current.get("version") or 0) == knowledge.VERSION:
            continue
        profile["popularity"] = popularity
        _apply_research(conn, profile)
        if not (profile.get("knowledge") or {}).get("require_verified"):
            continue
        conn.execute(
            "UPDATE stations SET profile_json=?, updated_at=? WHERE id=?",
            (json.dumps(profile, ensure_ascii=False), now_iso(), row["id"]),
        )
        changed += 1
    return changed


def _energy_hint(text: str) -> tuple[float | None, float | None]:
    norm = normalize_text(text)
    high = r"\b(?:aggressive|intense|intensity|heavy|heavier|heaviest|hard hitting|harder|hardest|explosive|ferocious|brutal|high energy|very energetic)\b"
    low = r"\b(?:chill|chilled|mellow|calm|soft|gentle|quiet|relaxing|laid back|low energy|easy)\b"
    upbeat = r"\b(?:upbeat|energetic|lively|party|dance|feel good|driving|workout|powerful)\b"
    dark = r"\b(?:dark|moody|brooding|melancholy|atmospheric)\b"
    if re.search(high, norm):
        return 0.68, 1.0
    if re.search(low, norm):
        return 0.0, 0.38
    if re.search(upbeat, norm):
        return 0.55, 0.92
    if re.search(dark, norm):
        return 0.32, 0.68
    return None, None


def _familiarity_hint(text: str) -> int:
    norm = normalize_text(text)
    if re.search(r"\b(?:deep cuts?|deeper cuts?|album cuts?|obscure|b sides?|rarities)\b", norm):
        return -1
    if re.search(r"\b(?:hits?|familiar|popular|singles|greatest)\b", norm):
        return 1
    return 0


def _popularity_hint(text: str) -> dict | None:
    norm = normalize_text(text)
    if re.search(r"\b(?:one[- ]hit wonders?|one hit wonder)\b", norm):
        kind, label = "one_hit_wonders", "One-hit-wonder preference"
    elif re.search(r"\b(?:deep cuts?|obscure tracks?|b sides?|rarities)\b", norm):
        kind, label = "deep_cuts", "Deep-cut preference"
    elif re.search(r"\b(?:radio hits?|chart hits?|hit songs?|hits|huge)\b", norm):
        kind, label = "hits", "Radio-hit preference"
    elif re.search(r"\b(?:popular|favorites?|familiar|greatest)\b", norm):
        kind, label = "popular", "Popular-song preference"
    else:
        return None
    return {
        "kind": kind,
        "label": label,
        "requested": True,
        "catalog_supported": False,
        "note": (
            "The local catalog has no verified radio chart or popularity data; "
            "this is retained as a ranking preference, not a guarantee."
        ),
    }


def _chart_hint(text: str, year_ranges: list[list[int]]) -> dict:
    """Classify explicit rank/radio-format intent without inventing evidence."""
    norm = normalize_text(text)
    max_peak = None
    if re.search(r"\b(?:number[- ]one|number 1|no\.?\s*1|#1)\b", norm):
        max_peak = 1
    elif re.search(r"\btop\s*40\b", norm):
        max_peak = 40
    chart_requested = bool(
        max_peak is not None
        or re.search(r"\b(?:hits?|radio|charts?|top\s*40|biggest)\b", norm)
    )
    requested_source = "billboard_hot_100"
    requested_label = "Billboard Hot 100"
    if re.search(r"\b(?:mainstream rock|album rock|rock radio|classic rock)\b", norm):
        requested_source = "billboard_mainstream_rock"
        requested_label = "Mainstream Rock"
    elif re.search(r"\b(?:alternative|modern rock)\b", norm):
        requested_source = "billboard_alternative_airplay"
        requested_label = "Alternative Airplay"
    elif re.search(r"\b(?:pop radio|pop airplay|pop songs?|pop hits?)\b", norm):
        requested_source = "billboard_pop_songs"
        requested_label = "Billboard Pop Airplay"
    elif re.search(r"\brock\b", norm):
        requested_source = "billboard_hot_rock_songs"
        requested_label = "Billboard Hot Rock Songs"
    elif re.search(r"\b(?:r and b|r&b|rnb|hip hop|hip-hop)\b", norm):
        requested_source = "billboard_hot_rnb_hiphop_songs"
        requested_label = "Billboard R&B/Hip-Hop Songs"
    elif re.search(r"\bcountry\b", norm):
        requested_source = "billboard_hot_country_songs"
        requested_label = "Billboard Hot Country Songs"
    source = requested_source
    fallback = False
    note = None
    meta = knowledge.CHART_SOURCES.get(source)
    if meta is None:
        source = "billboard_hot_100"
        fallback = True
        note = f"{requested_label} historical data is unavailable; using Billboard Hot 100 evidence."
    elif year_ranges:
        starts = [int(item[0]) for item in year_ranges]
        ends = [int(item[1]) for item in year_ranges]
        if max(starts) > int(meta["years"][1]) or min(ends) < int(meta["years"][0]):
            source = "billboard_hot_100"
            fallback = True
            note = (
                f"{requested_label} data does not cover the requested years; "
                "using Billboard Hot 100 evidence."
            )
    return {
        "requested_source": requested_source,
        "source": source,
        "requested_label": requested_label,
        "max_peak": max_peak,
        "fallback": fallback,
        "requested": chart_requested,
        "note": note,
    }


def _profile_popularity(profile: dict, description: str = "") -> dict | None:
    return profile.get("popularity") or _popularity_hint(description)


def _summary_era(profile: dict) -> str:
    ranges = [
        [int(item[0]), int(item[1])]
        for item in (profile.get("year_ranges") or [])
        if len(item) >= 2
    ]
    if not ranges:
        return ""
    start = min(item[0] for item in ranges)
    end = max(item[1] for item in ranges)
    # For consecutive decade ranges, a compact year span is clearer than
    # "80s & 90s" in a one-line summary.
    if all(item[0] % 10 == 0 and item[1] == item[0] + 9 for item in ranges):
        return f"{start}–{end}"
    return _join_labels(_era_labels(ranges))


def _station_summary(profile: dict, description: str = "") -> str:
    """Concise visible criteria, never accumulated refinement instructions."""
    pop = _profile_popularity(profile, description)
    artists = list(profile.get("artists") or [])
    lanes = list(profile.get("lanes") or [])
    families = [family_label(f) for f in profile.get("families") or []]
    moods = list(profile.get("moods") or [])
    era = _summary_era(profile)
    if lanes:
        style = " + ".join(lane.get("label", "") for lane in lanes if lane.get("label"))
    elif artists:
        style = "Music like " + " & ".join(artists[:2])
    elif families:
        style = _join_labels(families[:3])
    elif moods:
        style = _join_labels([mood.title() for mood in moods[:2]])
    else:
        style = ""
    knowledge_spec = profile.get("knowledge") or {}
    if knowledge_spec.get("require_verified"):
        label = str(knowledge_spec.get("label") or "Billboard Hot 100 hits")
        if style and era:
            return f"{label} · {style} from {era}."
        if style:
            return f"{label} · {style}."
        if era:
            return f"{label} from {era}."
        return f"{label}."
    if pop:
        label = pop.get("label") or "Popularity preference"
        if style and era:
            return f"{label} · {style} from {era}."
        if style:
            return f"{label} · {style}."
        if era:
            return f"{label} from {era}."
        return f"{label}."
    if style and era:
        return f"{style} from {era}."
    if style:
        return f"{style}."
    if era:
        return f"Music from {era}."
    return "Broad library selection."


def _name_looks_like_instruction(name: str | None) -> bool:
    norm = normalize_text(name)
    if not norm:
        return False
    return bool(
        re.search(r"\b(?:this|it)\s+(?:needs|should|has)\s+to\b", norm)
        or re.search(r"\bonly\s+(?:include|play|use|add)\b", norm)
        or re.search(r"\bmake\s+(?:this|it)\s+(?:more|less|heavier|lighter)\b", norm)
        or re.search(r"\b(?:add|remove|exclude|drop|keep)\b.*\b(?:songs?|music|tracks?|artists?|bands?)\b", norm)
        or re.search(r"\bmore\s+.+\s+less\s+", norm)
    )


def _work_safe_hint(text: str) -> str | None:
    norm = normalize_text(text)
    if re.search(r"\b(?:family friendly|clean|work safe|kid friendly|no swearing|no profanity)\b", norm):
        return "strict"
    if re.search(r"\b(?:no explicit|explicit free|clean version)\b", norm):
        return "exclude_unsafe"
    return None


def _discovery_hint(text: str) -> int | None:
    norm = normalize_text(text)
    if re.search(r"\b(?:adventurous|very adventurous|wild|deep discovery|explore everything)\b", norm):
        return 3
    if re.search(r"\b(?:discovery|deep cuts?|deeper cuts?|new music|explore|off the beaten path)\b", norm):
        return 2
    if re.search(r"\b(?:some new|a little new|light discovery|mix it up)\b", norm):
        return 1
    if re.search(r"\b(?:familiar|hits|comfort|same old|no discovery)\b", norm):
        return 0
    return None


def _artist_families(conn: sqlite3.Connection, artists: Iterable[str]) -> dict[str, float]:
    names = [a for a in artists if a]
    if not names:
        return {}
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        f"""SELECT genre_family, genre_family2, count(*) c
            FROM tracks WHERE available=1 AND artist COLLATE NOCASE IN ({placeholders})
            GROUP BY genre_family, genre_family2""",
        names,
    ).fetchall()
    weights: dict[str, float] = {}
    for row in rows:
        count = int(row["c"] or 0)
        for family in (row["genre_family"], row["genre_family2"]):
            if family:
                weights[family] = max(weights.get(family, 0.0), 0.8 if count else 0.5)
    return weights


def _compute_related(
    conn: sqlite3.Connection,
    artists: list[str],
    families: list[str],
    year_min: int | None,
    year_max: int | None,
    *,
    limit: int = MAX_RELATED,
    discovery: int = 0,
) -> list[str]:
    """Return only locally evidenced similar artists.

    Broad family membership, mood, collaboration, and shared personnel are not
    accepted here; ``director`` applies the conservative compatibility gate and
    caches accepted relations with provenance.
    """
    if not artists:
        return []
    return [
        item["name"] for item in director.similar_artists(
            conn, artists, discovery=discovery, limit=limit,
        )
    ]


def _era_labels(ranges: Iterable[Iterable[int]]) -> list[str]:
    labels: list[str] = []
    for raw in ranges:
        try:
            start, end = int(raw[0]), int(raw[1])
        except (TypeError, ValueError, IndexError):
            continue
        if start % 10 == 0 and end == start + 9:
            labels.append(f"{start}s" if start >= 2000 else f"{str(start)[2:]}s")
        elif start == end:
            labels.append(str(start))
        else:
            labels.append(f"{start}–{end}")
    return labels


def _join_labels(labels: list[str], conj: str = "&") -> str:
    labels = [label for label in labels if label]
    if not labels:
        return ""
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} {conj} {labels[1]}"
    return ", ".join(labels[:-1]) + f" {conj} " + labels[-1]


def _name_for(description: str, seed_type: str, artists: list[str], families: list[str],
              moods: list[str], year_ranges: Iterable[Iterable[int]] | None = None,
              *, requested_artists: list[str] | None = None,
              unmatched_artists: list[str] | None = None,
              energy_min: float | None = None,
              lanes: list[dict] | None = None,
              popularity: dict | None = None) -> str:
    if lanes and len(lanes) >= 2:
        labels = [lane.get("label", "") for lane in lanes if lane.get("label")]
        if labels:
            return " + ".join(labels)[:120]
    era = _join_labels(_era_labels(year_ranges or []))
    requested = [name for name in (requested_artists or []) if name]
    unmatched = [name for name in (unmatched_artists or []) if name]
    composite = bool(requested and (len(requested) > 1 or unmatched))
    if artists and not composite:
        return f"{artists[0]} Radio"
    if composite or (requested and not artists):
        # A multi-artist or partially unavailable request needs an identity
        # representing the whole request, not just the first playable artist.
        intensity = "Heavy" if energy_min is not None and float(energy_min) >= 0.60 else ""
        specific = [
            family_label(family) for family in families
            if family not in {"pop", "rock"}
        ]
        if not specific:
            specific = [family_label(family) for family in families[:1]]
        label = " ".join(specific[:2])
        parts = [era, intensity, label]
        name = " ".join(part for part in parts if part).strip()
        if name:
            return name
    if families:
        label = _join_labels([family_label(f) for f in families[:2]])
        base = f"{era} {label}".strip() if era else f"{label} Radio"
        if popularity and popularity.get("kind") == "hits":
            return f"{base} Radio Hits".strip()
        return base
    if popularity and era:
        labels = {
            "hits": "Radio Hits",
            "popular": "Popular Songs",
            "deep_cuts": "Deep Cuts",
            "one_hit_wonders": "One-Hit Wonders",
        }
        label = labels.get(popularity.get("kind"), "Hits")
        return f"{era} {label}".strip()
    if moods:
        label = _join_labels([mood.title() for mood in moods[:2]])
        return f"{era} {label}".strip() if era else f"{label} Radio"
    if description:
        cleaned = re.sub(r"\s+", " ", description).strip()
        return cleaned[:60].title() or "Library Radio"
    return "Library Radio"


def parse_profile(
    conn: sqlite3.Connection,
    *,
    description: str | None = None,
    artists: list[str] | None = None,
    genres: list[str] | None = None,
    moods: list[str] | None = None,
    era: str | None = None,
    seed_type: str | None = None,
    seed_value: str | None = None,
    discovery: int | None = None,
    work_safe: str | None = None,
) -> dict:
    text = (description or "").strip()
    explicit_artists = [a.strip() for a in (artists or []) if a and a.strip()]
    explicit_genres = [g.strip() for g in (genres or []) if g and g.strip()]
    explicit_moods = [m.strip().lower() for m in (moods or []) if m and m.strip()]

    if seed_type == "artist" and seed_value:
        explicit_artists.append(seed_value.strip())
        text = text or seed_value
    elif seed_type == "genre" and seed_value:
        explicit_genres.append(seed_value.strip())
        text = text or seed_value
    elif seed_type == "mood" and seed_value:
        explicit_moods.append(seed_value.strip().lower())
        text = text or seed_value
    elif seed_value and not seed_type:
        text = text or seed_value

    positive_text = _positive_text(text)
    norm_text = normalize_text(positive_text)
    reincluded_families = _reincluded_families(text, conn)
    only_families, only_artists, only_years = _only_exclusion_terms(conn, text)
    excluded_families = [
        family for family in dict.fromkeys([
            *_negatives(text, conn),
            *only_families,
        ])
        if family not in reincluded_families
    ]
    excluded_artists = list(dict.fromkeys([
        *_negated_artists(conn, text),
        *only_artists,
    ]))
    excluded_year_ranges = _merge_ranges(
        _negated_years(text), only_years,
    )
    excluded_artist_lower = {name.lower() for name in excluded_artists}
    requested_artists = list(dict.fromkeys([
        *explicit_artists,
        *_requested_artist_names(positive_text),
    ]))
    matched_requested, unresolved_requested, artist_status = _artist_statuses(
        conn, requested_artists,
    ) if requested_artists else ([], [], {})
    detected_artists = [
        artist for artist in dict.fromkeys([
            *explicit_artists,
            *_find_artists(conn, positive_text),
            *matched_requested,
        ])
        if artist.lower() not in excluded_artist_lower
    ]
    if not requested_artists and detected_artists:
        requested_artists = list(detected_artists)
        matched_requested, unresolved_requested, artist_status = _artist_statuses(
            conn, requested_artists,
        )
    unmatched_artists = [
        name for name, status in artist_status.items()
        if status == "not_in_library"
    ]
    enrichment_only_artists = [
        name for name, status in artist_status.items()
        if status == "enrichment_only"
    ]
    text_families = detect_families(positive_text)
    detected_genres = list(dict.fromkeys([*explicit_genres, *text_families]))
    canonical_genres: list[str] = []
    for genre in detected_genres:
        if genre in FAMILY_LABELS:
            canonical_genres.append(genre)
        else:
            canonical_genres.extend(detect_families(genre))
    canonical_genres = list(dict.fromkeys(canonical_genres))

    detected_moods = list(dict.fromkeys([*explicit_moods, *detect_moods(positive_text)]))
    lane_specs = [] if detected_artists else _lane_specs(conn, positive_text)
    if lane_specs and all(lane.get("year_ranges") for lane in lane_specs):
        year_ranges = _merge_ranges(*(lane["year_ranges"] for lane in lane_specs))
    elif lane_specs:
        # At least one lane is era-independent. Do not present a global era
        # restriction that would hide the other lane's full-range intent.
        year_ranges = []
    else:
        year_ranges = _era_ranges(era or positive_text)
    year_min = year_ranges[0][0] if year_ranges else None
    year_max = year_ranges[-1][1] if year_ranges else None
    popularity = _popularity_hint(positive_text)
    chart_intent = _chart_hint(positive_text, year_ranges)
    if not popularity and chart_intent.get("requested"):
        popularity = {
            "kind": "hits",
            "label": "Chart hits",
            "requested": True,
            "catalog_supported": False,
            "note": "Chart-rank intent was detected from the request.",
        }
    holiday_allowed = _holiday_requested(positive_text)
    subgenres = [
        term for term in _subgenre_terms(positive_text)
        if not (_subgenre_families(term) & set(reincluded_families))
    ]
    subgenre_count = _subgenre_count(conn, subgenres)
    subgenre_gated = bool(subgenres and subgenre_count >= 4)
    energy_min, energy_max = _energy_hint(positive_text)
    familiarity = _familiarity_hint(positive_text)

    if discovery is None:
        discovery = _discovery_hint(text)
    if discovery is None:
        discovery = 0
    discovery = max(0, min(3, int(discovery)))
    # Work-safe is an explicit station preference. Do not infer it from
    # description wording such as "music for the shop" or "clean".
    work_safe = validate_policy(work_safe or "off")

    # A genre word inside an artist name ("Alpha Rock") must not turn a clear
    # artist request into a mixed station. Families from the artist only are
    # metadata; the artist gate remains seed + evidenced similar artists.
    artist_families = set(_artist_families(conn, detected_artists))
    if lane_specs:
        lane_families = [
            family for lane in lane_specs for family in lane.get("families", [])
        ]
        canonical_genres = list(dict.fromkeys([*canonical_genres, *lane_families]))
    genre_requested = bool(lane_specs or explicit_genres) or bool(
        set(canonical_genres) - artist_families
    )
    weights: dict[str, float] = {}
    if lane_specs:
        for lane in lane_specs:
            for family in lane.get("families", []):
                weights[family] = 1.0
    elif detected_artists:
        for family, weight in _artist_families(conn, detected_artists).items():
            weights[family] = max(weights.get(family, 0.0), weight)
        for family in canonical_genres:
            if genre_requested:
                weights[family] = max(weights.get(family, 0.0), 1.0)
    elif canonical_genres:
        for family in canonical_genres:
            weights[family] = 1.0
    elif detected_moods:
        # Mood chooses a coherent identity palette; it does not pull in every
        # family that has ever been tagged with that mood.
        for family in mood_identity_families(detected_moods):
            weights[family] = max(weights.get(family, 0.0), 0.65)
    elif holiday_allowed and "holiday" in canonical_genres:
        weights["holiday"] = 1.0

    for family in excluded_families:
        weights.pop(family, None)
    families = sorted(weights, key=lambda f: (-weights[f], family_label(f)))

    # Explicit requests for multiple families are allowed (e.g. "rock and
    # soul"). Accidental cross-genre expansion is not: adjacency must stay in
    # the same musical-identity cluster.
    adjacent = adjacent_families(
        families, threshold=0.45, limit=12, exclude=set(excluded_families)
    ) if families else {}
    adjacent = {
        family: weight for family, weight in adjacent.items()
        if any(same_identity(family, core) for core in families)
    } if adjacent else {}

    fallback = not families and not detected_artists
    if fallback and holiday_allowed:
        weights["holiday"] = 1.0
        families = ["holiday"]
        fallback = False

    if lane_specs:
        inferred_seed = "mixed"
    elif detected_artists and not genre_requested and not detected_moods:
        inferred_seed = "artist"
    elif canonical_genres and not detected_artists and not detected_moods:
        inferred_seed = "genre"
    elif detected_moods and not detected_artists and not canonical_genres:
        inferred_seed = "mood"
    else:
        inferred_seed = "mixed"

    related_detail: list[dict] = []
    if detected_artists:
        related_detail = director.similar_artists(
            conn, detected_artists, discovery=discovery,
            limit={0: 32, 1: 40, 2: 40, 3: 40}[discovery],
        )
        excluded_lower = {name.lower() for name in excluded_artists}
        related_detail = [
            item for item in related_detail
            if item["name"].lower() not in excluded_lower
        ]
    related = [item["name"] for item in related_detail]

    name = _name_for(
        positive_text, inferred_seed, detected_artists, families, detected_moods,
        year_ranges, requested_artists=requested_artists,
        unmatched_artists=unmatched_artists, energy_min=energy_min,
        lanes=lane_specs, popularity=popularity,
    )
    intent = {
        "version": 2,
        "method": "local_semantic_director_v2",
        "description": text,
        "artists": detected_artists,
        "requested_artists": requested_artists,
        "unmatched_artists": unmatched_artists,
        "enrichment_only_artists": enrichment_only_artists,
        "artist_status": artist_status,
        "genres": [family_label(f) for f in families],
        "subgenres": subgenres,
        "moods": detected_moods,
        "year_ranges": year_ranges,
        "exclude_families": excluded_families,
        "exclude_artists": excluded_artists,
        "reincluded_families": reincluded_families,
        "exclude_years": excluded_year_ranges,
        "energy_min": energy_min,
        "energy_max": energy_max,
        "familiarity": familiarity,
        "holiday_allowed": holiday_allowed,
        "discovery": discovery,
        "mood_only": bool(detected_moods and not detected_artists and not genre_requested),
        "lanes": lane_specs,
        "popularity": popularity,
        "chart_intent": chart_intent,
        "original_description": text,
        "refinement_history": [],
        "parser_version": PARSER_VERSION,
        "confidence": 0.9 if (detected_artists or canonical_genres or detected_moods) else 0.55,
    }
    profile = {
            "version": 2,
            "director_version": director.DIRECTOR_VERSION,
            "method": director.SIMILARITY_METHOD,
            "artists": detected_artists,
            "requested_artists": requested_artists,
            "unmatched_artists": unmatched_artists,
            "enrichment_only_artists": enrichment_only_artists,
            "artist_status": artist_status,
            "families": families,
            "explicit_genres": [
                f for f in canonical_genres if f not in excluded_families
            ] if genre_requested else [],
            "family_weights": {f: round(weights[f], 3) for f in families},
            "adjacent_families": adjacent,
            "exclude_families": excluded_families,
            "exclude_artists": excluded_artists,
            "reincluded_families": reincluded_families,
            "exclude_year_ranges": excluded_year_ranges,
            "moods": detected_moods,
            "genres": [family_label(f) for f in families],
            "subgenres": subgenres,
            "subgenre_gated": subgenre_gated,
            "subgenre_matches": subgenre_count,
            "year_min": year_min,
            "year_max": year_max,
            "year_ranges": year_ranges,
            "energy_min": energy_min,
            "energy_max": energy_max,
            "familiarity": familiarity,
            "holiday_allowed": holiday_allowed,
            "related_artists": related,
            "related_detail": related_detail,
            "fallback": fallback,
            "mood_only": intent["mood_only"],
            "popularity": popularity,
            "chart_intent": chart_intent,
            "original_description": text,
            "refinement_history": [],
            "intent": intent,
            "parsed_with": {
                "discovery": discovery, "work_safe": work_safe,
                "director_version": director.DIRECTOR_VERSION,
                "parser_version": PARSER_VERSION,
            },
            "lanes": lane_specs,
            "parser_version": PARSER_VERSION,
        }
    profile, _warnings = _normalize_profile_filters(conn, profile)
    _annotate_lane_counts(conn, profile, discovery, work_safe)
    return {
        "name": name,
        "seed_type": seed_type or inferred_seed,
        "description": text,
        "profile": profile,
        "discovery": discovery,
        "work_safe": work_safe,
    }


def refresh_legacy_profiles(conn: sqlite3.Connection) -> int:
    """Re-parse pre-M4 station profiles so identity/holiday gates apply.

    Playback queues are not destroyed here; the next refill and all new station
    starts use the refreshed profile.
    """
    rows = conn.execute("SELECT * FROM stations ORDER BY id").fetchall()
    changed = 0
    for row in rows:
        profile = _load_profile(row)
        # Ephemeral genre stations are generated with a current profile and must
        # keep their exact-genre identity; never turn them into saved stations.
        if profile.get("ephemeral"):
            continue
        current_parser = (
            int(profile.get("version", 1)) >= 2
            and int(profile.get("parser_version", 0)) >= PARSER_VERSION
        )
        current_director = (
            int(profile.get("director_version", 0)) >= director.DIRECTOR_VERSION
        )
        if current_parser and current_director:
            continue
        # A similarity-model change does not invalidate the saved station
        # identity. Re-parse only genuinely old profiles; otherwise refresh just
        # the related-artist evidence and keep explicit exclusions, era, lanes,
        # and any custom station name intact.
        if current_parser:
            updated = dict(profile)
            if updated.get("artists"):
                limit = {0: 32, 1: 40, 2: 40, 3: 40}.get(
                    int(row["discovery"]), 32,
                )
                try:
                    related_detail = director.similar_artists(
                        conn, list(updated.get("artists") or []),
                        discovery=int(row["discovery"]), limit=limit,
                    )
                except Exception:
                    logger.exception(
                        "station_related_refresh_failed station=%s", row["id"],
                    )
                    continue
                excluded_lower = {
                    name.lower() for name in updated.get("exclude_artists", [])
                }
                related_detail = [
                    item for item in related_detail
                    if item["name"].lower() not in excluded_lower
                ]
                updated["related_detail"] = related_detail
                updated["related_artists"] = [
                    item["name"] for item in related_detail
                ]
            updated["director_version"] = director.DIRECTOR_VERSION
            updated["method"] = director.SIMILARITY_METHOD
            parsed_with = dict(updated.get("parsed_with") or {})
            parsed_with["director_version"] = director.DIRECTOR_VERSION
            updated["parsed_with"] = parsed_with
            conn.execute(
                "UPDATE stations SET profile_json=?, updated_at=? WHERE id=?",
                (json.dumps(updated, ensure_ascii=False), now_iso(), row["id"]),
            )
            changed += 1
            continue
        try:
            parsed = parse_profile(
                conn,
                description=row["description"],
                discovery=int(row["discovery"]),
                work_safe=row["work_safe"],
            )
        except Exception:
            logger.exception("station_profile_refresh_failed station=%s", row["id"])
            continue
        # Rename only a name that was generated from the old profile. A custom
        # listener name is left untouched, while mixed stations get the new
        # lane-aware name instead of the old globally-ANDed label.
        old_years = list(profile.get("year_ranges", []))
        old_auto_name = _name_for(
            row["description"] or "", row["seed_type"],
            list(profile.get("artists", [])), list(profile.get("families", [])),
            list(profile.get("moods", [])), old_years,
            requested_artists=list(profile.get("requested_artists", [])),
        )
        name = parsed["name"] if (row["name"] or "") == old_auto_name else row["name"]
        conn.execute(
            "UPDATE stations SET name=?, profile_json=?, seed_type=?, updated_at=? WHERE id=?",
            (name, json.dumps(parsed["profile"], ensure_ascii=False),
             parsed["seed_type"], now_iso(), row["id"]),
        )
        changed += 1
    return changed


SURPRISE_TEMPLATES = [
    "90s alternative rock",
    "80s rock",
    "70s rock",
    "90s hip hop",
    "2000s pop",
    "80s soul",
    "chill jazz",
    "aggressive metal",
    "upbeat 80s pop",
    "deep cuts 90s alternative",
    "driving 90s rock",
    "funky 70s soul",
    "acoustic folk",
    "electronic 2010s",
]


def surprise_station(
    conn: sqlite3.Connection,
    *,
    name: str | None = None,
    discovery: int | None = 1,
    work_safe: str | None = None,
    hint: str | None = None,
) -> dict:
    """Create a varied but internally coherent station without a seed artist."""
    rng = random.SystemRandom()
    candidates = list(SURPRISE_TEMPLATES)
    norm_hint = normalize_text(hint)
    if re.search(r"\b(?:melt(?:s|ing)? my face|face melting|brutal|aggressive|heavy|metal)\b", norm_hint):
        intense = [
            item for item in candidates
            if "metal" in item or "aggressive" in item
        ]
        if intense:
            candidates = intense
    rng.shuffle(candidates)
    chosen = None
    scored: list[tuple[int, str]] = []
    for description in candidates:
        parsed = parse_profile(
            conn, description=description, discovery=discovery,
            work_safe=work_safe,
        )
        clauses, params = _base_clauses(
            profile=parsed["profile"], discovery=parsed["discovery"],
            work_safe=parsed["work_safe"], recent_ids=(),
        )
        count = int(conn.execute(
            "SELECT count(*) FROM tracks t WHERE " + " AND ".join(clauses), params,
        ).fetchone()[0])
        if count >= 8:
            scored.append((count, description))
    if scored:
        chosen = rng.choice([description for _count, description in scored])
    else:
        chosen = "90s alternative rock"
    return create_station(
        conn, name=name, description=chosen, discovery=discovery,
        work_safe=work_safe,
    )


def create_station(
    conn: sqlite3.Connection,
    *,
    name: str | None = None,
    description: str | None = None,
    artists: list[str] | None = None,
    genres: list[str] | None = None,
    moods: list[str] | None = None,
    era: str | None = None,
    seed_type: str | None = None,
    seed_value: str | None = None,
    discovery: int | None = None,
    work_safe: str | None = None,
    surprise: bool = False,
    ephemeral: bool = False,
    exact_genre: str | None = None,
) -> dict:
    if surprise or _surprise_requested(description):
        return surprise_station(
            conn, name=name, discovery=discovery, work_safe=work_safe,
            hint=description,
        )
    parsed = parse_profile(
        conn,
        description=description,
        artists=artists,
        genres=genres,
        moods=moods,
        era=era,
        seed_type=seed_type,
        seed_value=seed_value,
        discovery=discovery,
        work_safe=work_safe,
    )
    _apply_research(conn, parsed["profile"])
    final_name = (name or parsed["name"]).strip()[:120] or "Station"
    if ephemeral:
        parsed["profile"]["ephemeral"] = True
    if exact_genre:
        parsed["profile"]["exact_genre"] = exact_genre.strip()
    now = now_iso()
    cur = conn.execute(
        """INSERT INTO stations(name, description, seed_type, profile_json,
                                discovery, work_safe, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (final_name, parsed["description"], parsed["seed_type"],
         json.dumps(parsed["profile"], ensure_ascii=False),
         parsed["discovery"], parsed["work_safe"], now, now),
    )
    return station_payload(conn, station_row(conn, int(cur.lastrowid)), include_safety=True)


def update_station(
    conn: sqlite3.Connection,
    station_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    artists: list[str] | None = None,
    genres: list[str] | None = None,
    moods: list[str] | None = None,
    era: str | None = None,
    seed_type: str | None = None,
    seed_value: str | None = None,
    discovery: int | None = None,
    work_safe: str | None = None,
) -> dict:
    row = station_row(conn, station_id)
    if row is None:
        raise LookupError("station not found")
    # A rename is independent of selection criteria. Do not re-parse the
    # description and do not touch queues/profiles for a name-only edit.
    if (
        name is not None
        and description is None
        and artists is None
        and genres is None
        and moods is None
        and era is None
        and seed_type is None
        and seed_value is None
        and discovery is None
        and work_safe is None
    ):
        final_name = name.strip()[:120] or row["name"]
        conn.execute(
            "UPDATE stations SET name=?, updated_at=? WHERE id=?",
            (final_name, now_iso(), station_id),
        )
        return station_payload(conn, station_row(conn, station_id), include_safety=True)
    old = _load_profile(row)
    old_desc = row["description"]
    # Only pass stored fields when there is no description to re-parse; passing
    # old families as explicit genres would turn a discovery/safety edit into a
    # genre station and defeat the M4 identity gate.
    has_description = bool((description if description is not None else old_desc).strip())
    parsed = parse_profile(
        conn,
        description=description if description is not None else old_desc,
        artists=artists if artists is not None else (
            None if has_description else old.get("artists")
        ),
        genres=genres if genres is not None else (
            None if has_description else old.get("families")
        ),
        moods=moods if moods is not None else (
            None if has_description else old.get("moods")
        ),
        era=era,
        seed_type=seed_type or row["seed_type"],
        seed_value=seed_value,
        discovery=discovery if discovery is not None else row["discovery"],
        work_safe=work_safe if work_safe is not None else row["work_safe"],
    )
    _apply_research(conn, parsed["profile"])
    final_name = (name if name is not None else row["name"]).strip()[:120] or row["name"]
    now = now_iso()
    conn.execute(
        """UPDATE stations SET name=?, description=?, seed_type=?, profile_json=?,
                  discovery=?, work_safe=?, updated_at=? WHERE id=?""",
        (final_name, parsed["description"], parsed["seed_type"],
         json.dumps(parsed["profile"], ensure_ascii=False),
         parsed["discovery"], parsed["work_safe"], now, station_id),
    )
    # Editing station metadata must not replace another device's active queue.
    # Existing queues keep playing; the updated profile is used by future fills.
    if parsed["work_safe"] == "strict":
        revalidate_work_safe_queues(conn, station_id=station_id, count=10)
    return station_payload(conn, station_row(conn, station_id), include_safety=True)


def refine_station(
    conn: sqlite3.Connection,
    station_id: int,
    request: str,
    *,
    discovery: int | None = None,
    work_safe: str | None = None,
    name: str | None = None,
) -> dict:
    """Apply a natural-language change to an existing station's criteria.

    The request is interpreted into a structured delta, then merged into the
    station's authoritative profile. This is deliberately not a text append:
    the resulting families, artists, eras, exclusions, moods and energy bounds
    are what the selection engine uses for future fills.
    """
    row = station_row(conn, station_id)
    if row is None:
        raise LookupError("station not found")
    text = (request or "").strip()
    if not text:
        raise ValueError("describe the change first")
    old = _load_profile(row)
    try:
        delta = parse_profile(conn, description=text)
    except ValueError:
        # An unparseable "like <artist>" edit should not wipe the station.
        delta = parse_profile(conn, description=text.replace("like ", " ", 1))
    delta_profile = delta["profile"]
    norm = normalize_text(text)

    replace = bool(re.search(
        r"\b(?:make (?:it|this)|turn (?:it|this) into|switch to|change to|"
        r"instead|replace (?:it|this) with|become)\b", norm,
    )) and bool(delta_profile.get("families") or delta_profile.get("artists"))

    old_artists = list(old.get("artists", []))
    new_artists = [a for a in delta_profile.get("artists", []) if a]
    old_requested = list(old.get("requested_artists", []) or old_artists)
    requested_artists = list(dict.fromkeys(
        ([] if replace and new_artists else old_requested)
        + list(delta_profile.get("requested_artists", []) or new_artists)
    ))
    artist_status: dict[str, str] = {}
    if requested_artists:
        _matched_requested, _unresolved_requested, artist_status = _artist_statuses(
            conn, requested_artists,
        )
    artists = list(dict.fromkeys(
        ([] if replace and new_artists else old_artists) + new_artists
    ))

    old_weights = {
        family: float(weight)
        for family, weight in (old.get("family_weights") or {}).items()
        if family
    }
    if not old_weights:
        old_weights = {family: 1.0 for family in old.get("families", []) if family}
    delta_weights = {
        family: float(weight)
        for family, weight in (delta_profile.get("family_weights") or {}).items()
        if family
    }
    weights = {} if replace and (delta_profile.get("families") or new_artists) else dict(old_weights)
    # A mood-only phrase ("keep it upbeat") supplies mood/energy, not a new
    # three-family palette. Only explicit genres or added artists extend identity.
    if new_artists or delta_profile.get("explicit_genres"):
        for family in delta_profile.get("families", []):
            weights[family] = max(weights.get(family, 0.0), delta_weights.get(family, 1.0))

    explicit = list(old.get("explicit_genres", []))
    if replace:
        explicit = list(delta_profile.get("explicit_genres", []))
    else:
        explicit = list(dict.fromkeys([*explicit, *delta_profile.get("explicit_genres", [])]))

    soft_families = _softened_families(text, conn)
    soft_set = set(soft_families)
    old_subgenres = list(old.get("subgenres", []))
    reincluded_families = _reincluded_families(text, conn)
    reincluded_set = set(reincluded_families)
    replace_exclusions = _replace_exclusions(text)
    if replace_exclusions:
        excluded_families = [
            family for family in delta_profile.get("exclude_families", [])
            if family not in soft_set and family not in reincluded_set
        ]
        excluded_artists = list(dict.fromkeys(
            delta_profile.get("exclude_artists", [])
        ))
        excluded_years = list(delta_profile.get("exclude_year_ranges", []))
    else:
        excluded_families = list(dict.fromkeys([
            *old.get("exclude_families", []),
            *[family for family in delta_profile.get("exclude_families", [])
              if family not in soft_set],
        ]))
        excluded_artists = list(dict.fromkeys([
            *old.get("exclude_artists", []),
            *delta_profile.get("exclude_artists", []),
        ]))
        excluded_years = _merge_ranges(
            old.get("exclude_year_ranges", []),
            delta_profile.get("exclude_year_ranges", []),
        )
    excluded_families = [
        family for family in excluded_families
        if family not in reincluded_set
    ]
    excluded_lower = {value.lower() for value in excluded_artists}
    artists = [artist for artist in artists if artist.lower() not in excluded_lower]
    requested_artists = [
        name for name in requested_artists if name.lower() not in excluded_lower
    ]
    if requested_artists:
        _matched_requested, _unresolved_requested, artist_status = _artist_statuses(
            conn, requested_artists,
        )
    unmatched_artists = [
        name for name, status in artist_status.items()
        if status == "not_in_library"
    ]
    enrichment_only_artists = [
        name for name, status in artist_status.items()
        if status == "enrichment_only"
    ]

    for family in soft_families:
        if family in weights:
            weights[family] = min(weights[family], 0.35)
    for family in excluded_families:
        weights.pop(family, None)
    explicit = [family for family in explicit if family not in excluded_families]

    old_ranges = list(old.get("year_ranges", []))
    if not old_ranges and old.get("year_min") is not None and old.get("year_max") is not None:
        old_ranges = [[int(old["year_min"]), int(old["year_max"])]]
    delta_ranges = list(delta_profile.get("year_ranges", []))
    if replace and delta_ranges:
        year_ranges = _merge_ranges(delta_ranges)
    else:
        year_ranges = _merge_ranges(old_ranges, delta_ranges)
    year_ranges = _subtract_ranges(year_ranges, delta_profile.get("exclude_year_ranges", []))
    year_min = year_ranges[0][0] if year_ranges else None
    year_max = year_ranges[-1][1] if year_ranges else None
    chart_intent = delta_profile.get("chart_intent") or old.get("chart_intent") or {}
    if _popularity_hint(text):
        chart_intent = _chart_hint(text, year_ranges)

    moods = list(dict.fromkeys([
        *( [] if replace and delta_profile.get("moods") else old.get("moods", [])),
        *delta_profile.get("moods", []),
    ]))
    subgenres = [
        term for term in dict.fromkeys([
            *old.get("subgenres", []),
            *delta_profile.get("subgenres", []),
        ])
        if not (_subgenre_families(term) & reincluded_set)
    ]
    subgenre_count = _subgenre_count(conn, subgenres)

    energy_min = delta_profile.get("energy_min")
    energy_max = delta_profile.get("energy_max")
    if energy_min is None:
        energy_min = old.get("energy_min")
    if energy_max is None:
        energy_max = old.get("energy_max")
    if energy_min is not None and energy_max is not None and energy_min > energy_max:
        energy_min, energy_max = energy_max, energy_min
    familiarity = int(delta_profile.get("familiarity") or old.get("familiarity") or 0)
    holiday_allowed = bool(old.get("holiday_allowed") or delta_profile.get("holiday_allowed"))

    if discovery is None:
        hint = _discovery_hint(text)
        explicit_off = bool(re.search(
            r"\b(?:discovery off|no discovery|turn off discovery|same old|comfort)\b",
            norm,
        ))
        if hint is not None and hint > 0:
            discovery = hint
        elif explicit_off:
            discovery = 0
        else:
            # A popularity/refinement phrase must not silently change an
            # existing discovery preference.
            discovery = int(row["discovery"])
    discovery = max(0, min(3, int(discovery)))
    if work_safe is None:
        work_safe = row["work_safe"]
    work_safe = validate_policy(work_safe)

    # Seed artists bring their local-family evidence, but they never override an
    # explicit exclusion or turn the station into a broad family-only request.
    if artists:
        for family, weight in _artist_families(conn, artists).items():
            weights[family] = max(weights.get(family, 0.0), weight)
    if not weights and moods:
        for family in mood_identity_families(moods):
            weights[family] = max(weights.get(family, 0.0), 0.65)

    families = sorted(
        (family for family in weights if family not in excluded_families),
        key=lambda f: (-weights[f], family_label(f)),
    )
    adjacent = adjacent_families(
        families, threshold=0.45, limit=12, exclude=set(excluded_families),
    ) if families else {}
    adjacent = {
        family: weight for family, weight in adjacent.items()
        if any(same_identity(family, core) for core in families)
    } if adjacent else {}

    related_detail: list[dict] = []
    if artists:
        related_detail = director.similar_artists(
            conn, artists, discovery=discovery,
            limit={0: 32, 1: 40, 2: 40, 3: 40}[discovery],
        )
        related_detail = [
            item for item in related_detail
            if item["name"].lower() not in excluded_lower
        ]
    related = [item["name"] for item in related_detail]

    delta_lanes = list(delta_profile.get("lanes") or [])
    if delta_lanes:
        lanes = delta_lanes
    elif replace and (delta_profile.get("families") or new_artists):
        lanes = []
    else:
        lanes = list(old.get("lanes") or [])
    # A refined mixed station keeps its lane structure unless the request
    # explicitly replaces the station's musical identity.
    explicit_genres = list(dict.fromkeys(explicit))
    genre_requested = bool(explicit)
    if artists and not genre_requested and not moods:
        seed_type = "artist"
    elif explicit and not artists and not moods:
        seed_type = "genre"
    elif moods and not artists and not explicit:
        seed_type = "mood"
    else:
        seed_type = "mixed"
    fallback = not families and not artists
    mood_only = bool(moods and not artists and not genre_requested)

    original_description = old.get("original_description") or row["description"] or ""
    refinement_history = list(old.get("refinement_history") or [])
    if text not in [item.get("request") for item in refinement_history if isinstance(item, dict)]:
        refinement_history.append({"request": text, "at": now_iso()})
    popularity = delta_profile.get("popularity") or old.get("popularity")
    applied_changes: list[str] = []
    if replace_exclusions:
        labels = [
            *[family_label(f) for f in excluded_families],
            *excluded_artists,
            *[f"{start}–{end}" for start, end in excluded_years],
        ]
        applied_changes.append(
            "Replaced exclusions with: " + (", ".join(labels) if labels else "none")
        )
    restored = [
        family_label(f) for f in reincluded_families
    ]
    if restored:
        applied_changes.append(
            "Included genres: " + ", ".join(restored)
        )
    dropped_subgenres = [
        term for term in old_subgenres if term not in subgenres
    ]
    if dropped_subgenres:
        applied_changes.append(
            "Removed subgenre gate: "
            + ", ".join(f"“{term}”" for term in dropped_subgenres)
        )
    # Refinement must never become the station title. Only the explicit Rename
    # action (PATCH name only) may change the name.
    final_name = (name if name is not None else row["name"]).strip()[:120] or row["name"]
    description = original_description
    intent = {
        "version": 2,
        "method": "local_semantic_director_v2_refine",
        "description": description,
        "request": text,
        "artists": artists,
        "requested_artists": requested_artists,
        "unmatched_artists": unmatched_artists,
        "enrichment_only_artists": enrichment_only_artists,
        "artist_status": artist_status,
        "genres": [family_label(f) for f in families],
        "subgenres": subgenres,
        "moods": moods,
        "year_ranges": year_ranges,
        "exclude_families": excluded_families,
        "exclude_artists": excluded_artists,
        "reincluded_families": reincluded_families,
        "exclude_years": excluded_years,
        "energy_min": energy_min,
        "energy_max": energy_max,
        "familiarity": familiarity,
        "holiday_allowed": holiday_allowed,
        "discovery": discovery,
        "mood_only": mood_only,
        "lanes": lanes,
        "popularity": popularity,
        "chart_intent": chart_intent,
        "original_description": original_description,
        "refinement_history": refinement_history,
        "applied_changes": applied_changes,
        "parser_version": PARSER_VERSION,
        "confidence": 0.9 if (artists or families or moods) else 0.55,
    }
    profile = {
        "version": 2,
        "director_version": director.DIRECTOR_VERSION,
        "method": director.SIMILARITY_METHOD,
        "artists": artists,
        "requested_artists": requested_artists,
        "unmatched_artists": unmatched_artists,
        "enrichment_only_artists": enrichment_only_artists,
        "artist_status": artist_status,
        "families": families,
        "explicit_genres": explicit,
        "family_weights": {f: round(float(weights[f]), 3) for f in families},
        "adjacent_families": adjacent,
        "exclude_families": excluded_families,
        "exclude_artists": excluded_artists,
        "reincluded_families": reincluded_families,
        "exclude_year_ranges": excluded_years,
        "moods": moods,
        "genres": [family_label(f) for f in families],
        "subgenres": subgenres,
        "subgenre_gated": bool(subgenres and subgenre_count >= 4),
        "subgenre_matches": subgenre_count,
        "applied_changes": applied_changes,
        "year_min": year_min,
        "year_max": year_max,
        "year_ranges": year_ranges,
        "energy_min": energy_min,
        "energy_max": energy_max,
        "familiarity": familiarity,
        "holiday_allowed": holiday_allowed,
        "related_artists": related,
        "related_detail": related_detail,
        "fallback": fallback,
        "mood_only": mood_only,
        "lanes": lanes,
        "popularity": popularity,
        "chart_intent": chart_intent,
        "original_description": original_description,
        "refinement_history": refinement_history,
        "parser_version": PARSER_VERSION,
        "intent": intent,
        "parsed_with": {
            "discovery": discovery,
            "work_safe": work_safe,
            "director_version": director.DIRECTOR_VERSION,
            "parser_version": PARSER_VERSION,
        },
    }
    profile, _normalized = _normalize_profile_filters(conn, profile)
    _annotate_lane_counts(conn, profile, discovery, work_safe)
    _apply_research(conn, profile)
    description = _station_summary(profile, original_description)
    intent["description"] = original_description
    intent["effective_description"] = description
    profile["intent"] = intent
    now = now_iso()
    conn.execute(
        """UPDATE stations SET name=?, description=?, seed_type=?, profile_json=?,
                  discovery=?, work_safe=?, updated_at=? WHERE id=?""",
        (final_name, description, seed_type, json.dumps(profile, ensure_ascii=False),
         discovery, work_safe, now, station_id),
    )
    if work_safe == "strict":
        revalidate_work_safe_queues(conn, station_id=station_id, count=10)
    return station_payload(conn, station_row(conn, station_id), include_safety=True)


def delete_station(conn: sqlite3.Connection, station_id: int) -> list[int]:
    """Delete a saved station and its transient queue/state records.

    Listening history, commentary history, tracks, metadata, and enrichment are
    intentionally preserved. All queue rows owned by the station are removed so
    a stale row cannot be claimed after the station is gone.
    """
    rows = conn.execute(
        """SELECT id FROM sessions
           WHERE station_id=?
              OR current_item_id IN (
                  SELECT id FROM queue_items WHERE station_id=?
              )""",
        (station_id, station_id),
    ).fetchall()
    session_ids = sorted(int(row["id"]) for row in rows)
    now = now_iso()
    with tx(conn):
        # A session's current pointer can outlive the queue row it names.
        conn.execute(
            """UPDATE sessions SET current_item_id=NULL, updated_at=?
               WHERE current_item_id IN (SELECT id FROM queue_items WHERE station_id=?)""",
            (now, station_id),
        )
        conn.execute("DELETE FROM queue_items WHERE station_id=?", (station_id,))
        conn.execute(
            "DELETE FROM commentary_pending WHERE session_id IN "
            "(SELECT id FROM sessions WHERE station_id=?)",
            (station_id,),
        )
        conn.execute(
            """UPDATE sessions SET current_item_id=NULL, position_seconds=0,
                      station_id=NULL, state='idle', updated_at=?
               WHERE station_id=?""",
            (now, station_id),
        )
        conn.execute("DELETE FROM stations WHERE id=?", (station_id,))
    return session_ids


def apply_station_change(conn: sqlite3.Connection, station_id: int) -> list[int]:
    """Invalidate queues of sessions using this station and refill them."""
    rows = conn.execute("SELECT id FROM sessions WHERE station_id=?", (station_id,)).fetchall()
    now = now_iso()
    session_ids = [int(row["id"]) for row in rows]
    for sid in session_ids:
        with tx(conn):
            conn.execute(
                "UPDATE queue_items SET status='skipped', reason='station updated', ended_at=? "
                "WHERE session_id=? AND status IN ('queued','playing')",
                (now, sid),
            )
            conn.execute(
                "UPDATE sessions SET current_item_id=NULL, position_seconds=0, "
                "updated_at=? WHERE id=?",
                (now, sid),
            )
        fill_station_queue(conn, sid, 8)
    return session_ids


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _in_clause(values: Iterable[str]) -> str:
    return ",".join("?" for _ in values)


def _level_families(profile: dict, discovery: int) -> tuple[list[str], dict[str, float]]:
    core = list(profile.get("families", []))
    adjacent_all = profile.get("adjacent_families", {}) or {}
    threshold = {0: 2.0, 1: 0.70, 2: 0.50, 3: 0.35}.get(discovery, 2.0)
    adjacent = {
        family: float(weight)
        for family, weight in adjacent_all.items()
        if float(weight) >= threshold and family not in core
    }
    # Keep the expansion bounded.
    adjacent = dict(sorted(adjacent.items(), key=lambda item: -item[1])[:8])
    return core, adjacent


def _non_song_clause(profile: dict) -> str | None:
    """Practical non-song gate for ordinary stations.

    A title alone is not enough. Short intro/outro/interlude/silence entries are
    excluded only when the catalog has no positive musical-family evidence; a
    legitimate full song named "Intro" therefore remains eligible. Explicit
    skits/spoken transitions are excluded unless the station asked for spoken
    material. `track_enrichment` is not joined here because the scanned catalog
    already carries the effective family/subgenre fields on `tracks`.
    """
    families = set(profile.get("families") or [])
    if "spoken" in families:
        return None
    explicit = [
        "lower(COALESCE(t.title,'')) LIKE '%skit%'",
        "lower(COALESCE(t.title,'')) LIKE '%spoken word%'",
        "lower(COALESCE(t.title,'')) LIKE '%dialogue%'",
        "lower(COALESCE(t.title,'')) LIKE '%interview%'",
        "lower(COALESCE(t.title,'')) LIKE '%voicemail%'",
        "lower(COALESCE(t.title,'')) LIKE '%sound effect%'",
        "lower(COALESCE(t.title,'')) LIKE '%commercial%'",
        "lower(COALESCE(t.title,'')) LIKE '%announcement%'",
        "lower(COALESCE(t.title,'')) LIKE '%monologue%'",
    ]
    short_forms = [
        "lower(trim(COALESCE(t.title,''))) IN ('intro','outro','interlude','silence')",
        "lower(COALESCE(t.title,'')) LIKE 'intro %'",
        "lower(COALESCE(t.title,'')) LIKE 'intro-%'",
        "lower(COALESCE(t.title,'')) LIKE 'outro %'",
        "lower(COALESCE(t.title,'')) LIKE 'interlude %'",
    ]
    musical_evidence = (
        "COALESCE(t.genre_family,'') NOT IN ('','other','spoken','soundtrack')"
    )
    short = (
        "(" + " OR ".join(short_forms) + ") "
        "AND COALESCE(t.duration,0) > 0 AND COALESCE(t.duration,0) <= 60 "
        f"AND NOT ({musical_evidence})"
    )
    explicit.append(short)
    parts = ["NOT (" + " OR ".join(explicit) + ")"]
    if "spoken" not in families:
        parts.append("COALESCE(t.genre_family,'') <> 'spoken'")
    return " AND ".join(parts)


def _base_clauses(
    *,
    profile: dict,
    discovery: int,
    work_safe: str,
    recent_ids: Iterable[int] = (),
    limit_recent: int = 200,
    require_chart: bool = True,
) -> tuple[list[str], list]:
    core, adjacent = _level_families(profile, discovery)
    excluded_families = list(profile.get("exclude_families", []))
    allowed = [f for f in core if f not in excluded_families]
    allowed += [f for f in adjacent if f not in excluded_families]
    seed_artists = list(profile.get("artists", []))
    pool_artists = list(dict.fromkeys([
        *seed_artists, *profile.get("related_artists", []),
    ])) if seed_artists else []
    explicit_genres = list(profile.get("explicit_genres", []))
    # Artist radio with an explicit genre request keeps the named artist plus
    # the requested genre lane. Do not silently widen back to all families
    # derived from the artist (for example John Mayer -> pop -> Taylor Swift).
    if pool_artists and explicit_genres:
        requested = [
            family for family in explicit_genres
            if family not in excluded_families
        ]
        if requested:
            allowed = requested
    allowed_identity: set[str] = set()
    for family in allowed:
        for members in IDENTITY_CLUSTERS.values():
            if family in members:
                allowed_identity.update(members)
                break

    clauses = ["t.available=1"]
    params: list = []
    safety_sql, safety_params = policy_sql(work_safe, "t")
    clauses.append(safety_sql)
    params.extend(safety_params)

    non_song = _non_song_clause(profile)
    if non_song:
        clauses.append(non_song)

    # Christmas/holiday is excluded unless the listener explicitly asked for it.
    if not profile.get("holiday_allowed", False):
        clauses.append(
            "NOT (COALESCE(t.genre_family,'')='holiday' "
            "OR COALESCE(t.genre_family2,'')='holiday' "
            "OR lower(COALESCE(t.genre,'')) LIKE '%christmas%' "
            "OR lower(COALESCE(t.genre,'')) LIKE '%xmas%' "
            "OR lower(COALESCE(t.genre,'')) LIKE '%holiday%')"
        )

    if excluded_families:
        placeholders = _in_clause(excluded_families)
        clauses.append(
            f"(t.genre_family IS NULL OR t.genre_family NOT IN ({placeholders})) "
            f"AND (t.genre_family2 IS NULL OR t.genre_family2 NOT IN ({placeholders}))"
        )
        params.extend(excluded_families)
        params.extend(excluded_families)

    excluded_artists = list(profile.get("exclude_artists", []))
    if excluded_artists:
        clauses.append(f"t.artist COLLATE NOCASE NOT IN ({_in_clause(excluded_artists)})")
        params.extend(excluded_artists)

    excluded_years = list(profile.get("exclude_year_ranges", []))
    for start_year, end_year in excluded_years:
        clauses.append("(t.year IS NULL OR t.year NOT BETWEEN ? AND ?)")
        params.extend([int(start_year), int(end_year)])

    # Verified chart evidence is an eligibility gate, not decoration. The
    # materialized hit table keeps this fast on the full 97k-track catalog.
    knowledge_spec = profile.get("knowledge") or {}
    if require_chart and knowledge_spec.get("require_verified"):
        source = str(knowledge_spec.get("source") or "")
        hit_clauses = ["hit.track_id=t.id", "hit.source=?", "hit.preferred=1"]
        hit_params: list = [source]
        max_peak = knowledge_spec.get("max_peak")
        if max_peak is not None:
            hit_clauses.append("hit.peak_position <= ?")
            hit_params.append(int(max_peak))
        ranges = list(profile.get("year_ranges", []))
        if ranges:
            range_clauses = []
            for start_year, end_year in ranges:
                range_clauses.append(
                    "(hit.year_start IS NOT NULL AND hit.year_end IS NOT NULL "
                    "AND hit.year_start <= ? AND hit.year_end >= ?)"
                )
                hit_params.extend([int(end_year), int(start_year)])
            hit_clauses.append("(" + " OR ".join(range_clauses) + ")")
        clauses.append(
            "EXISTS (SELECT 1 FROM music_hit_tracks hit WHERE "
            + " AND ".join(hit_clauses) + ")"
        )
        params.extend(hit_params)

    # Mixed-style stations use independent lanes. A track qualifies when it
    # satisfies any one lane; it never has to satisfy every requested style.
    lanes = list(profile.get("lanes") or [])
    use_lanes = len(lanes) >= 2 and not pool_artists
    if use_lanes:
        lane_sqls: list[str] = []
        for lane in lanes:
            lane_sql = _lane_family_sql(profile, lane, discovery, excluded_families)
            if lane_sql is None:
                continue
            clause, lane_params = lane_sql
            lane_sqls.append(clause)
            params.extend(lane_params)
        if lane_sqls:
            clauses.append("(" + " OR ".join(lane_sqls) + ")")
        else:
            use_lanes = False

    # Musical identity gate. An artist station stays within seed + evidenced
    # similar artists; it does not widen to the seed artist's broad family.
    if use_lanes:
        pass
    elif pool_artists and not explicit_genres:
        clauses.append(f"t.artist COLLATE NOCASE IN ({_in_clause(pool_artists)})")
        params.extend(pool_artists)
    elif allowed:
        if profile.get("mood_only"):
            # The identity palette is the station's genre commitment. A track
            # whose primary identity is metal/folk/etc. is not imported just
            # because a secondary tag happens to say rock or pop.
            families_sql = f"(t.genre_family IN ({_in_clause(allowed)}))"
            family_params = list(allowed)
        elif profile.get("lane_gate"):
            families_sql = f"(t.genre_family IN ({_in_clause(allowed)}))"
            family_params = list(allowed)
        else:
            identity = sorted(allowed_identity or set(allowed))
            families_sql = (
                f"(t.genre_family IN ({_in_clause(allowed)}) "
                f"OR (t.genre_family2 IN ({_in_clause(allowed)}) "
                f"AND (t.genre_family IS NULL OR t.genre_family IN ({_in_clause(identity)}))))"
            )
            family_params = [*allowed, *allowed, *identity]
        if pool_artists and explicit_genres:
            clauses.append(
                f"(t.artist COLLATE NOCASE IN ({_in_clause(pool_artists)}) OR {families_sql})"
            )
            params.extend(pool_artists)
            params.extend(family_params)
        else:
            clauses.append(families_sql)
            params.extend(family_params)
    elif pool_artists:
        clauses.append(f"t.artist COLLATE NOCASE IN ({_in_clause(pool_artists)})")
        params.extend(pool_artists)
    # else: intentional broad-library fallback

    exact_genre = profile.get("exact_genre")
    if exact_genre:
        clauses.append("t.genre = ? COLLATE NOCASE")
        params.append(exact_genre)

    if not use_lanes and profile.get("subgenre_gated") and profile.get("subgenres"):
        sub_clauses = []
        for term in profile["subgenres"]:
            sub_clauses.append(
                "(lower(COALESCE(t.genre,'')) LIKE ? OR lower(COALESCE(t.subgenre,'')) LIKE ?)"
            )
            params.extend([f"%{term}%", f"%{term}%"])
        clauses.append("(" + " OR ".join(sub_clauses) + ")")

    ranges = [] if use_lanes else list(profile.get("year_ranges", []))
    if not ranges and profile.get("year_min") is not None and profile.get("year_max") is not None:
        ranges = [[int(profile["year_min"]), int(profile["year_max"])]]
    if ranges:
        expansion = {0: 0, 1: 3, 2: 5, 3: 10}.get(discovery, 0)
        year_clauses = []
        for start_year, end_year in ranges:
            year_clauses.append("t.year BETWEEN ? AND ?")
            params.extend([int(start_year) - expansion, int(end_year) + expansion])
        clauses.append("(" + " OR ".join(year_clauses) + ")")

    recent = list(dict.fromkeys(int(i) for i in recent_ids))[-limit_recent:]
    if recent:
        clauses.append(f"t.id NOT IN ({_in_clause(recent)})")
        params.extend(recent)
    return clauses, params


def _candidate_rows(
    conn: sqlite3.Connection,
    *,
    profile: dict,
    discovery: int,
    work_safe: str,
    recent_ids: Iterable[int],
    limit: int = CANDIDATE_LIMIT,
) -> list[sqlite3.Row]:
    clauses, params = _base_clauses(
        profile=profile, discovery=discovery, work_safe=work_safe, recent_ids=recent_ids
    )
    sql = (
        "SELECT t.* FROM tracks t WHERE " + " AND ".join(clauses) +
        " ORDER BY RANDOM() LIMIT ?"
    )
    rows = conn.execute(sql, [*params, limit]).fetchall()

    # Artist radio must not rely on random chance to surface the seed artist.
    # The seed sample keeps safety and explicit exclusions, but bypasses the
    # optional popularity/chart-evidence gate: a named artist is not erased by
    # a supporting "hits" preference.
    seed_artists = list(profile.get("artists", []))
    if seed_artists:
        seed_clauses, seed_params = _base_clauses(
            profile=profile, discovery=discovery, work_safe=work_safe,
            recent_ids=recent_ids, require_chart=False,
        )
        seed_clauses.append(
            f"t.artist COLLATE NOCASE IN ({_in_clause(seed_artists)})"
        )
        seed_params.extend(seed_artists)
        seed_sql = (
            "SELECT t.* FROM tracks t WHERE " + " AND ".join(seed_clauses) +
            " ORDER BY RANDOM() LIMIT 60"
        )
        seed_rows = conn.execute(seed_sql, seed_params).fetchall()
        seen = {int(row["id"]) for row in rows}
        for row in seed_rows:
            if int(row["id"]) not in seen:
                rows.insert(0, row)

    # Guarantee that evidenced similar artists reach the pool even when their
    # catalogs are smaller than the seed artist's. Without this, a random pool
    # can make an artist station look like a single-artist loop.
    related_artists = list(profile.get("related_artists", []))
    if related_artists:
        rel_clauses, rel_params = _base_clauses(
            profile=profile, discovery=discovery, work_safe=work_safe,
            recent_ids=recent_ids,
        )
        rel_clauses.append(
            f"t.artist COLLATE NOCASE IN ({_in_clause(related_artists)})"
        )
        rel_params.extend(related_artists)
        rel_sql = (
            "SELECT t.* FROM tracks t WHERE " + " AND ".join(rel_clauses) +
            " ORDER BY RANDOM() LIMIT 160"
        )
        seen = {int(row["id"]) for row in rows}
        for row in conn.execute(rel_sql, rel_params).fetchall():
            if int(row["id"]) not in seen:
                rows.append(row)

    # Mixed-style lanes need guaranteed representation in the candidate pool.
    # A single OR query over a large lane can otherwise crowd a smaller lane
    # out of the random sample.
    lanes = list(profile.get("lanes") or [])
    if len(lanes) >= 2 and not seed_artists:
        seen = {int(row["id"]) for row in rows}
        for lane in lanes:
            lane_profile = _lane_profile(profile, lane)
            lane_clauses, lane_params = _base_clauses(
                profile=lane_profile, discovery=discovery, work_safe=work_safe,
                recent_ids=recent_ids,
            )
            lane_sql = (
                "SELECT t.* FROM tracks t WHERE " + " AND ".join(lane_clauses) +
                " ORDER BY RANDOM() LIMIT 80"
            )
            for row in conn.execute(lane_sql, lane_params).fetchall():
                if int(row["id"]) not in seen:
                    rows.append(row)
                    seen.add(int(row["id"]))
    return rows


def _energy_bounds(profile: dict) -> tuple[float | None, float | None]:
    low = profile.get("energy_min")
    high = profile.get("energy_max")
    if low is not None or high is not None:
        return (
            float(low) if low is not None else 0.0,
            float(high) if high is not None else 1.0,
        )
    moods = set(profile.get("moods") or [])
    high_moods = {"workout", "upbeat", "industrial", "funky"}
    low_moods = {"chill", "focus", "romantic", "latenight", "sunday", "acoustic"}
    has_high = bool(moods & high_moods)
    has_low = bool(moods & low_moods)
    if has_high and not has_low:
        return 0.55, 1.0
    if has_low and not has_high:
        return 0.0, 0.45
    if has_high and has_low:
        return 0.35, 0.75
    return None, None


def _year_in_era(year: int | None, profile: dict, discovery: int) -> tuple[bool, bool]:
    if year is None:
        return False, False
    expansion = {0: 0, 1: 3, 2: 5, 3: 10}.get(discovery, 0)
    ranges = list(profile.get("year_ranges", []))
    if ranges:
        year = int(year)
        if any(start <= year <= end for start, end in ranges):
            return True, False
        if any(start - expansion <= year <= end + expansion for start, end in ranges):
            return False, True
        return False, False
    y0, y1 = profile.get("year_min"), profile.get("year_max")
    if y0 is not None and y1 is not None:
        year = int(year)
        if int(y0) <= year <= int(y1):
            return True, False
        if int(y0) - expansion <= year <= int(y1) + expansion:
            return False, True
    return False, False


def _lane_match_indices(profile: dict, row: sqlite3.Row, discovery: int) -> list[int]:
    lanes = list(profile.get("lanes") or [])
    if len(lanes) < 2:
        return []
    raw_genre = normalize_text(" ".join([
        str(row["genre"] or ""), str(row["subgenre"] or ""),
    ]))
    matched: list[int] = []
    for index, lane in enumerate(lanes):
        lane_profile = _lane_profile(profile, lane)
        core, adjacent = _level_families(lane_profile, discovery)
        allowed = [
            family for family in [*core, *adjacent]
            if family not in profile.get("exclude_families", [])
        ]
        if allowed and row["genre_family"] not in allowed:
            continue
        if lane.get("subgenre_gated") and lane.get("subgenres"):
            if not any(term in raw_genre for term in lane["subgenres"]):
                continue
        ranges = list(lane.get("year_ranges") or [])
        if ranges:
            year = row["year"]
            if year is None:
                continue
            expansion = {0: 0, 1: 3, 2: 5, 3: 10}.get(discovery, 0)
            if not any(
                int(start) - expansion <= int(year) <= int(end) + expansion
                for start, end in ranges
            ):
                continue
        matched.append(index)
    return matched


def _seed_rotation_state(
    recent_artists: Iterable[str], seed_artists: set[str], *,
    planned: int = 0,
) -> tuple[int, int]:
    """Return (recent seed count, allowed seed count) for a bounded window.

    The selector may run with one-track queue top-ups. A fixed batch quota then
    degenerates into a 100% seed quota. Use the recent artist context instead so
    the same target holds for single tracks and full previews. ``planned`` lets
    a full refill/preview budget its seed slots across the tracks it is about
    to add instead of judging only the already-played window.
    """
    window = [str(a).lower() for a in recent_artists if a][:8]
    budget = len(window) + max(0, int(planned))
    if budget <= 0:
        return 0, 1
    cap = max(1, int(budget * 0.25 + 0.5))
    return sum(1 for artist in window if artist in seed_artists), cap


def _score_row(
    row: sqlite3.Row,
    *,
    profile: dict,
    discovery: int,
    recent_artists: list[str],
    recent_albums: list[str],
    recent_core_count: int,
    adjacent_selected: int,
    selected_count: int,
    previous_row: sqlite3.Row | None = None,
    play_count: int = 0,
    selected_artists: set[str] | None = None,
    selected_artist_counts: dict[str, int] | None = None,
    lane_indices: list[int] | None = None,
    lane_counts: dict[int, int] | None = None,
    knowledge_evidence: dict | None = None,
) -> tuple[float, list[str]]:
    core, adjacent = _level_families(profile, discovery)
    core_set = set(core)
    seed_artists = {a.lower() for a in profile.get("artists", [])}
    related = {a.lower() for a in profile.get("related_artists", [])}
    artist = (row["artist"] or "").lower()
    album = (row["album"] or "").lower()
    families = {f for f in (row["genre_family"], row["genre_family2"]) if f}
    reasons: list[str] = []
    score = 0.0

    if artist in seed_artists:
        score += 30
        recent_seed_count, seed_cap = _seed_rotation_state(recent_artists, seed_artists)
        if recent_seed_count >= seed_cap:
            # Keep the named artist recognisable without turning a long queue
            # or a one-track top-up into a two-artist loop.
            score -= 45
            reasons.append("seed rotation cap")
        elif seed_cap - recent_seed_count <= 1:
            # One reserved slot at most: do not let the seed bonus outrank the
            # whole related pool, or the next slot is always the seed again.
            score -= 8
            reasons.append("seed rotation reserve")
        reasons.append("core artist")
    elif artist in related:
        score += 14
        reasons.append("similar artist")

    if families & core_set:
        score += 12
        reasons.append("core identity")
    if knowledge_evidence:
        peak = knowledge_evidence.get("peak")
        if peak is not None:
            if int(peak) <= 10:
                score += 8
            elif int(peak) <= 40:
                score += 5
            else:
                score += 2
            reasons.append("verified chart hit")
        if knowledge_evidence.get("preferred"):
            score += 3
            reasons.append("preferred chart recording")
        weeks = int(knowledge_evidence.get("weeks") or 0)
        if weeks:
            score += min(3.0, weeks / 15.0)
    if lane_indices:
        missing_lanes = [
            index for index in lane_indices
            if int((lane_counts or {}).get(index, 0)) == 0
        ]
        if missing_lanes:
            score += 20
            reasons.append("lane representation")
        elif selected_count:
            target = max(1, selected_count // max(1, len(profile.get("lanes") or [])))
            if any(int((lane_counts or {}).get(index, 0)) < target for index in lane_indices):
                score += 5
                reasons.append("lane balance")
    adjacent_matches = {f: adjacent[f] for f in families if f in adjacent and f not in core_set}
    if adjacent_matches:
        score += 4 * max(adjacent_matches.values())
        reasons.append("neighbouring identity")

    # Specific subgenre evidence is more useful than broad family membership.
    terms = list(profile.get("subgenres", []))
    if terms:
        raw = normalize_text(" ".join([
            str(row["genre"] or ""), str(row["subgenre"] or ""),
        ]))
        if any(term in raw for term in terms):
            score += 9
            reasons.append("requested subgenre")

    in_era, near_era = _year_in_era(row["year"], profile, discovery)
    if in_era:
        score += 8
        reasons.append("era")
    elif near_era:
        score += 3
        reasons.append("near era")

    # Mood/energy are secondary ranking signals. Candidate eligibility has
    # already passed the identity gate above, so these cannot import a foreign
    # artist or genre on their own.
    station_moods = set(profile.get("moods") or [])
    try:
        track_moods = set(json.loads(row["moods_json"] or "[]"))
    except (TypeError, ValueError):
        track_moods = set()
    if station_moods and track_moods:
        overlap = station_moods & track_moods
        if overlap:
            score += min(6.0, 3.0 * len(overlap))
            reasons.append("mood match")
    low, high = _energy_bounds(profile)
    if low is not None and high is not None and row["energy"] is not None:
        energy = float(row["energy"])
        if low <= energy <= high:
            score += 5
            reasons.append("energy match")
        else:
            distance = min(abs(energy - low), abs(energy - high))
            score -= min(6.0, 8.0 * distance)
            reasons.append("energy mismatch")

    # Continuous programming: prefer a musically continuous next record. This
    # is a small tie-breaker, never an identity gate.
    if previous_row is not None:
        prev_families = {
            f for f in (previous_row["genre_family"], previous_row["genre_family2"]) if f
        }
        if prev_families and families:
            if prev_families & families:
                score += 2
                reasons.append("continuous identity")
            else:
                score -= 4
                reasons.append("identity jump")
        if previous_row["energy"] is not None and row["energy"] is not None:
            jump = abs(float(previous_row["energy"]) - float(row["energy"]))
            if jump <= 0.15:
                score += 2
                reasons.append("energy continuity")
            elif jump >= 0.5:
                score -= 4
                reasons.append("energy jump")

    familiarity = int(profile.get("familiarity", 0) or 0)
    if familiarity < 0 and play_count:
        score -= min(5.0, 0.8 * play_count)
        reasons.append("deep cut")
    elif familiarity > 0 and play_count:
        score += min(5.0, 0.8 * play_count)
        reasons.append("familiar")
    if row["enrichment_source"] and float(row["enrichment_confidence"] or 0) >= 0.6:
        score += 1.5
        reasons.append("enriched metadata")

    if selected_artists is not None and artist and artist not in selected_artists:
        score += 1 if knowledge_evidence else 4
        reasons.append("artist variety")
    repeated_artist_count = int((selected_artist_counts or {}).get(artist, 0))
    if repeated_artist_count:
        # Chart hits are naturally concentrated around major artists. Allow a
        # measured repeat rate there while keeping ordinary stations diverse.
        repeat_penalty = 1.0 if knowledge_evidence else 10.0
        score -= repeat_penalty * repeated_artist_count
        reasons.append("artist rotation")
    if knowledge_evidence and repeated_artist_count >= 3:
        # A long chart run can still become a Billy Joel marathon. Keep major
        # artists repeatable, but bound per-preview concentration.
        score -= 1000
        reasons.append("hit artist cap")
    if recent_artists:
        if artist in seed_artists:
            if artist == recent_artists[0]:
                score -= 10
                reasons.append("recent artist")
            elif artist in recent_artists[:2]:
                score -= 2
        elif artist == recent_artists[0]:
            score -= 18
            reasons.append("recent artist")
        elif artist in recent_artists[:2]:
            score -= 12
            reasons.append("recent artist")
        elif artist in recent_artists[:4]:
            score -= 5
    if album and recent_albums and album == recent_albums[0]:
        score -= 12
        reasons.append("recent album")
    elif album and album in recent_albums[:2]:
        score -= 5

    if seed_artists and artist in seed_artists:
        if recent_core_count >= 3:
            score -= 4
            reasons.append("core rotation")
        elif recent_core_count == 0:
            score += 12
            reasons.append("core rotation")

    if adjacent_matches and selected_count:
        cap = {0: 0.0, 1: 0.20, 2: 0.35, 3: 0.50}.get(discovery, 0.0)
        if adjacent_selected / selected_count >= cap:
            score -= 20
            reasons.append("discovery cap")
    if discovery and (families & core_set) == set() and artist not in seed_artists:
        score += 2 * discovery
        reasons.append("discovery")

    score += random.random() * 2.0
    return score, reasons


def select_tracks(
    conn: sqlite3.Connection,
    station,
    count: int,
    *,
    recent_track_ids: Iterable[int] = (),
    recent_artists: Iterable[str] = (),
    recent_albums: Iterable[str] = (),
    previous_track_id: int | None = None,
) -> list[dict]:
    profile = _load_profile(station)
    discovery = int(station["discovery"])
    work_safe = station["work_safe"]
    count = max(1, min(200, int(count)))
    recent_ids = set(int(i) for i in recent_track_ids)
    recent_artist_list = [a for a in recent_artists if a]
    recent_album_list = [a for a in recent_albums if a]
    selected: list[dict] = []
    adjacent_selected = 0
    seed_artists = {a.lower() for a in profile.get("artists", [])}
    previous_row = None
    if previous_track_id is not None:
        previous_row = conn.execute(
            "SELECT * FROM tracks WHERE id=?", (int(previous_track_id),)
        ).fetchone()
    play_counts = {
        int(row["track_id"]): int(row["c"])
        for row in conn.execute(
            "SELECT track_id, count(*) AS c FROM play_history GROUP BY track_id"
        ).fetchall()
    }
    selected_artists: set[str] = {a.lower() for a in recent_artist_list[:4]}
    selected_artist_counts: dict[str, int] = {}
    lane_counts: dict[int, int] = {}

    # One bounded candidate pool per fill/preview is plenty for coherence and
    # keeps live refills fast. It is refilled only when exhausted.
    pool = _candidate_rows(
        conn, profile=profile, discovery=discovery, work_safe=work_safe,
        recent_ids=recent_ids,
    )
    # Artist radio keeps a real seed lane. This is deliberately a quota, not a
    # tie-break bonus: without it a broad/hit-driven station can play for hours
    # without featuring the artist in its name.
    seed_target = 0
    seed_interval = 1
    seed_selected = 0
    if seed_artists and count >= 4:
        seed_pool_size = sum(
            1 for row in pool
            if (row["artist"] or "").lower() in seed_artists
        )
        if seed_pool_size:
            seed_target = min(
                seed_pool_size,
                max(1, int(count * 0.25 + 0.5)),
            )
            seed_interval = max(1, count // seed_target)
    if seed_artists:
        recent_seed_count, seed_cap = _seed_rotation_state(
            recent_artist_list, seed_artists, planned=count,
        )
        seed_target = min(seed_target, max(0, seed_cap - recent_seed_count))
    knowledge_required = bool((profile.get("knowledge") or {}).get("require_verified"))
    knowledge_sources = [str((profile.get("knowledge") or {}).get("source") or "")] if knowledge_required else []
    knowledge_scores = knowledge.evidence_scores(
        conn, [int(row["id"]) for row in pool], sources=knowledge_sources,
    ) if knowledge_required else {}
    for _ in range(count):
        if not pool:
            pool = _candidate_rows(
                conn, profile=profile, discovery=discovery, work_safe=work_safe,
                recent_ids=recent_ids,
            )
            if not pool:
                break
            knowledge_scores = knowledge.evidence_scores(
                conn, [int(row["id"]) for row in pool], sources=knowledge_sources,
            ) if knowledge_required else {}
        recent_core_count = sum(
            1 for artist in recent_artist_list[:4] if artist.lower() in seed_artists
        )
        scored = []
        for row in pool:
            lane_indices = _lane_match_indices(profile, row, discovery)
            score, reasons = _score_row(
                row,
                profile=profile,
                discovery=discovery,
                recent_artists=recent_artist_list,
                recent_albums=recent_album_list,
                recent_core_count=recent_core_count,
                adjacent_selected=adjacent_selected,
                selected_count=len(selected),
                previous_row=previous_row,
                play_count=play_counts.get(int(row["id"]), 0),
                selected_artists=selected_artists,
                selected_artist_counts=selected_artist_counts,
                lane_indices=lane_indices,
                lane_counts=lane_counts,
                knowledge_evidence=knowledge_scores.get(int(row["id"])),
            )
            scored.append((score, reasons, row, lane_indices))
        scored.sort(key=lambda item: item[0], reverse=True)

        # Rotate between mixed-style lanes so a large, high-scoring lane cannot
        # crowd a smaller requested lane out of the queue or preview.
        profiles_lanes = list(profile.get("lanes") or [])
        if len(profiles_lanes) >= 2:
            available_lanes = [
                index for index in range(len(profiles_lanes))
                if any(index in item[3] for item in scored)
            ]
            if len(available_lanes) >= 2:
                desired = min(
                    available_lanes,
                    key=lambda index: (lane_counts.get(index, 0), index),
                )
                lane_scored = [item for item in scored if desired in item[3]]
                if lane_scored:
                    scored = lane_scored

        # Reserve evenly spaced slots for the named artist when one is due.
        # If the seed is blocked by artist spacing, the normal lane proceeds
        # and the quota is retried at the next interval.
        seed_lower = {a.lower() for a in seed_artists}
        recent_seed_count, seed_cap = _seed_rotation_state(
            recent_artist_list, seed_artists,
        )
        if (
            seed_target
            and seed_selected < seed_target
            and recent_seed_count < seed_cap
            and len(selected) % seed_interval == 0
        ):
            seed_scored = [
                item for item in scored
                if (item[2]["artist"] or "").lower() in seed_lower
            ]
            if seed_scored:
                scored = seed_scored

        # Prefer the best candidate that respects tight artist/album spacing.
        picked = None
        for _score, reasons, row, lane_indices in scored:
            artist = (row["artist"] or "").lower()
            album = (row["album"] or "").lower()
            block = recent_artist_list[:1] if artist in seed_lower else recent_artist_list[:2]
            if artist and artist in [a.lower() for a in block]:
                continue
            if album and album in [a.lower() for a in recent_album_list[:1]]:
                continue
            picked = (_score, reasons, row, lane_indices)
            break
        if picked is None:
            picked = scored[0]

        score, reasons, row, lane_indices = picked
        payload = track_payload(row)
        payload["score"] = round(score, 2)
        payload["reasons"] = reasons
        evidence = knowledge_scores.get(int(row["id"]))
        if evidence:
            payload["chart_evidence"] = evidence
        selected.append(payload)
        picked_id = int(row["id"])
        pool = [candidate for candidate in pool if int(candidate["id"]) != picked_id]
        recent_ids.add(picked_id)
        if row["artist"]:
            recent_artist_list.insert(0, row["artist"])
            recent_artist_list = recent_artist_list[:8]
            selected_artists.add(row["artist"].lower())
            artist_key = row["artist"].lower()
            if artist_key in seed_lower:
                seed_selected += 1
            selected_artist_counts[artist_key] = selected_artist_counts.get(artist_key, 0) + 1
        for lane_index in lane_indices:
            lane_counts[lane_index] = lane_counts.get(lane_index, 0) + 1
        if row["album"]:
            recent_album_list.insert(0, row["album"])
            recent_album_list = recent_album_list[:4]
        previous_row = row
        core, adjacent = _level_families(profile, discovery)
        families = {f for f in (row["genre_family"], row["genre_family2"]) if f}
        if families & set(adjacent) and not (families & set(core)):
            adjacent_selected += 1

    # The per-pick quota can miss a slot when artist spacing blocks the seed at
    # exactly the due interval. Fill the remaining target from the seed pool so
    # an eight-track refill still meaningfully features its named artist.
    recent_seed_count, seed_cap = _seed_rotation_state(
        recent_artist_list, seed_artists,
    )
    if (
        seed_target and seed_selected < seed_target
        and recent_seed_count < seed_cap
    ):
        seed_rows = [
            row for row in pool
            if (row["artist"] or "").lower() in seed_lower
        ]
        replaceable = [
            index for index, item in enumerate(selected)
            if (item.get("artist") or "").lower() not in seed_lower
        ]
        for row in seed_rows[:seed_target - seed_selected]:
            if not replaceable:
                break
            # Prefer a slot whose neighbours are not the seed artist.
            chosen = None
            for index in replaceable:
                prev_artist = selected[index - 1].get("artist", "").lower() if index else ""
                next_artist = (
                    selected[index + 1].get("artist", "").lower()
                    if index + 1 < len(selected) else ""
                )
                if prev_artist not in seed_lower and next_artist not in seed_lower:
                    chosen = index
                    break
            if chosen is None:
                chosen = replaceable[-1]
            replaceable.remove(chosen)
            payload = track_payload(row)
            payload["score"] = 0
            payload["reasons"] = ["seed artist quota"]
            selected[chosen] = payload
            seed_selected += 1

    # A seed-filled slot must not create an artist marathon. Move a later
    # non-seed track into one of two adjacent seed slots when possible.
    if seed_target:
        for index in range(1, len(selected)):
            current_seed = (selected[index].get("artist") or "").lower() in seed_lower
            previous_seed = (selected[index - 1].get("artist") or "").lower() in seed_lower
            if not (current_seed and previous_seed):
                continue
            swap_index = next(
                (
                    candidate for candidate in range(index + 1, len(selected))
                    if (selected[candidate].get("artist") or "").lower() not in seed_lower
                    and (candidate == 0 or (selected[candidate - 1].get("artist") or "").lower() not in seed_lower)
                    and (candidate + 1 >= len(selected) or (selected[candidate + 1].get("artist") or "").lower() not in seed_lower)
                ),
                None,
            )
            if swap_index is not None:
                selected[index], selected[swap_index] = selected[swap_index], selected[index]
    return selected


def start_genre_station(
    conn: sqlite3.Connection,
    session_id: int,
    genre: str,
    *,
    discovery: int | None = None,
    work_safe: str | None = None,
) -> dict:
    """Start a continuous station for an exact library genre.

    The station is hidden from the saved-station list. It inherits the current
    session station's discovery/work-safe policy when those are not supplied,
    and replaces only this session's active queue.
    """
    genre = (genre or "").strip()
    if not genre:
        raise ValueError("genre is required")
    exact = conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND genre = ? COLLATE NOCASE",
        (genre,),
    ).fetchone()[0]
    if not int(exact):
        raise ValueError("genre not found in the available catalog")

    session = conn.execute(
        "SELECT station_id FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    current = station_row(conn, int(session["station_id"])) if (
        session is not None and session["station_id"] is not None
    ) else None
    if discovery is None:
        discovery = int(current["discovery"]) if current is not None else 0
    if work_safe is None:
        work_safe = current["work_safe"] if current is not None else "off"
    discovery = max(0, min(3, int(discovery)))

    # Reuse an existing hidden station only when its policy matches exactly.
    # Never mutate a saved station or another listener's active station.
    for row in conn.execute("SELECT * FROM stations ORDER BY id DESC").fetchall():
        profile = _load_profile(row)
        if (
            profile.get("ephemeral")
            and profile.get("exact_genre", "").lower() == genre.lower()
            and (row["description"] or "").strip().lower() == genre.lower()
            and int(row["discovery"]) == discovery
            and row["work_safe"] == work_safe
        ):
            start_station(conn, session_id, int(row["id"]))
            return station_payload(conn, row, include_safety=True)

    station = create_station(
        conn,
        name=f"{genre} Radio",
        description=genre,
        genres=[genre],
        seed_type="genre",
        seed_value=genre,
        discovery=discovery,
        work_safe=work_safe,
        ephemeral=True,
        exact_genre=genre,
    )
    if station.get("fallback"):
        delete_station(conn, int(station["id"]))
        raise ValueError("genre could not be mapped to a musical identity")
    start_station(conn, session_id, int(station["id"]))
    return station


def enqueue_safety_candidates(
    conn: sqlite3.Connection,
    station,
    *,
    limit: int = 8,
    recent_ids: Iterable[int] = (),
) -> int:
    """Queue a bounded set of unknown-safety recordings for a strict station.

    Strict selection cannot surface unknown tracks, so it cannot discover more
    safe tracks by itself. This helper uses the station's normal genre/era/chart
    gates with the safety gate removed, then queues only unknown recordings for
    recording-specific lyric research. It never broadens the station and never
    treats a candidate as safe before evidence exists.
    """
    if int(limit) <= 0 or station["work_safe"] != "strict":
        return 0
    profile = _load_profile(station)
    try:
        clauses, params = _base_clauses(
            profile=profile,
            discovery=int(station["discovery"]),
            work_safe="off",
            recent_ids=recent_ids,
        )
        now = now_iso()
        clauses.extend([
            "COALESCE(t.safety_status, 'unknown') = 'unknown'",
            "(te.track_id IS NULL OR (te.manual_override=0 AND "
            "(te.safety_status IS NULL OR te.safety_status='unknown')))",
            "(te.retry_after IS NULL OR te.retry_after <= ?)",
            "NOT EXISTS (SELECT 1 FROM research_queue rq "
            "WHERE rq.kind='track' AND rq.key=t.uid "
            "AND rq.state IN ('queued','running'))",
        ])
        params.append(now)
        rows = conn.execute(
            "SELECT t.uid, te.track_id AS te_id, te.retry_after "
            "FROM tracks t LEFT JOIN track_enrichment te ON te.track_id=t.id "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY CASE WHEN t.explicit_tag=0 THEN 0 "
            "WHEN t.explicit_tag IS NULL THEN 1 ELSE 2 END, t.id LIMIT ?",
            [*params, int(limit)],
        ).fetchall()
    except Exception:
        logger.exception("safety_candidates_query_failed station=%s", station["id"])
        return 0
    if not rows:
        return 0
    from . import enrichment
    added = 0
    for row in rows:
        force = bool(
            row["te_id"] is not None
            and (row["retry_after"] is None or row["retry_after"] <= now)
        )
        added += int(enrichment.enqueue_track_only(
            conn, row["uid"], priority=125, reason="station_safety",
            force=force, queue_max=200,
        ))
    if added:
        enrichment.stat_inc(conn, "safety_candidates_enqueued", added)
    return added


def enqueue_strict_station_safety_candidates(
    conn: sqlite3.Connection,
    *,
    per_station: int = 6,
) -> int:
    """Bound the safety-candidate sweep for saved strict stations at startup."""
    added = 0
    for row in conn.execute(
        "SELECT * FROM stations WHERE work_safe='strict' ORDER BY id"
    ).fetchall():
        added += enqueue_safety_candidates(conn, row, limit=per_station)
    return added


def fill_station_queue(conn: sqlite3.Connection, session_id: int, count: int = 8) -> int:
    row = conn.execute(
        "SELECT station_id FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    if row is None or row["station_id"] is None:
        return 0
    station = station_row(conn, int(row["station_id"]))
    if station is None:
        return 0
    queued = conn.execute(
        "SELECT count(*) FROM queue_items WHERE session_id=? "
        "AND status IN ('queued','playing') "
        "AND (station_id IS NULL OR station_id=?)",
        (session_id, station["id"]),
    ).fetchone()[0]
    needed = max(0, int(count) - int(queued))
    if needed <= 0:
        return 0

    history = conn.execute(
        """SELECT h.track_id, t.artist, t.album
           FROM play_history h JOIN tracks t ON t.id=h.track_id
           WHERE h.station_id=? ORDER BY h.id DESC LIMIT ?""",
        (station["id"], MAX_HISTORY),
    ).fetchall()
    # The parked/active queue is part of the recent listening context. Looking
    # only at play_history lets a refill append another track by the artist that
    # is already occupying the end of the queue, producing an artist marathon.
    queue_rows = conn.execute(
        """SELECT qi.track_id, t.artist, t.album
           FROM queue_items qi JOIN tracks t ON t.id=qi.track_id
           WHERE qi.session_id=? AND qi.track_id IS NOT NULL
             AND qi.status IN ('queued','playing')
             AND (qi.station_id IS NULL OR qi.station_id=?)
           ORDER BY qi.position DESC""",
        (session_id, station["id"]),
    ).fetchall()
    recent_track_ids = {int(h["track_id"]) for h in history}
    recent_track_ids.update(int(q["track_id"]) for q in queue_rows)
    recent_artists = (
        [q["artist"] for q in queue_rows if q["artist"]][:8]
        + [h["artist"] for h in history if h["artist"]]
    )[:8]
    recent_albums = (
        [q["album"] for q in queue_rows if q["album"]][:4]
        + [h["album"] for h in history if h["album"]]
    )[:4]
    previous_track_id = (
        int(queue_rows[0]["track_id"]) if queue_rows
        else (int(history[0]["track_id"]) if history else None)
    )

    selected = select_tracks(
        conn, station, needed,
        recent_track_ids=recent_track_ids,
        recent_artists=recent_artists,
        recent_albums=recent_albums,
        previous_track_id=previous_track_id,
    )
    if not selected and recent_track_ids:
        # A small eligible pool, or a long listening history, must not exhaust
        # the station permanently. Keep the active queue out of the refill so
        # nothing is duplicated, but let older history rotate back in.
        active_ids = {
            int(q["track_id"]) for q in queue_rows if q["track_id"] is not None
        }
        selected = select_tracks(
            conn, station, needed,
            recent_track_ids=active_ids,
            recent_artists=recent_artists,
            recent_albums=recent_albums,
            previous_track_id=previous_track_id,
        )
        if selected:
            logger.info(
                "station_history_relaxed station=%s session=%s needed=%s",
                station["id"], session_id, needed,
            )
    if not selected:
        if station["work_safe"] == "strict":
            try:
                enqueue_safety_candidates(conn, station, limit=8)
            except Exception:
                logger.exception(
                    "safety_candidates_enqueue_failed station=%s", station["id"],
                )
        logger.info(
            "station_exhausted station=%s session=%s policy=%s",
            station["id"], session_id, station["work_safe"],
        )
        return 0
    with tx(conn):
        position = conn.execute(
            "SELECT COALESCE(MAX(position), 0) FROM queue_items WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        for item in selected:
            position += 1
            track = conn.execute("SELECT id FROM tracks WHERE uid=?", (item["uid"],)).fetchone()
            if track is None:
                continue
            conn.execute(
                """INSERT INTO queue_items(session_id, position, track_id, status, station_id)
                   VALUES(?,?,?, 'queued', ?)""",
                (session_id, position, track["id"], station["id"]),
            )
    return len(selected)


def revalidate_work_safe_queues(
    conn: sqlite3.Connection,
    *,
    station_id: int | None = None,
    session_id: int | None = None,
    count: int = 10,
) -> dict:
    """Remove queued music that is not verified safe under Strict/ON.

    This is queue eligibility, not audio playback. The currently playing item is
    left alone; pending and restored queues are revalidated before future
    playback. The station selector then tops the queue back up.
    """
    params: list = []
    filters = [
        "q.status='queued'",
        "q.kind='music'",
        "st.work_safe='strict'",
        "COALESCE(t.safety_status, 'unknown') <> 'safe'",
    ]
    if station_id is not None:
        filters.append("st.id=?")
        params.append(int(station_id))
    if session_id is not None:
        filters.append("q.session_id=?")
        params.append(int(session_id))
    rows = conn.execute(
        """SELECT q.id, q.session_id
           FROM queue_items q
           JOIN sessions s ON s.id=q.session_id
           JOIN stations st ON st.id=s.station_id
           JOIN tracks t ON t.id=q.track_id
           WHERE """ + " AND ".join(filters),
        params,
    ).fetchall()
    if not rows:
        return {"rejected": 0, "sessions": 0}
    now = now_iso()
    session_ids = sorted({int(r["session_id"]) for r in rows})
    with tx(conn):
        conn.executemany(
            "UPDATE queue_items SET status='rejected', reason=?, ended_at=? WHERE id=?",
            [("work-safe: not verified safe", now, int(r["id"])) for r in rows],
        )
    for sid in session_ids:
        fill_station_queue(conn, sid, count)
    return {"rejected": len(rows), "sessions": len(session_ids)}


def _park_other_station_queue(
    conn: sqlite3.Connection, session_id: int, station_id: int, now: str
) -> None:
    """Stop active rows left behind by a previous station.

    A session can only play one station's queue at a time. Parking every
    non-target row prevents an old queued/playing item from being claimed after
    a station switch, even when the session's stored station id was already out
    of sync with the queue.
    """
    conn.execute(
        "UPDATE queue_items SET status='skipped', reason='station switch', ended_at=? "
        "WHERE session_id=? AND station_id IS NOT NULL AND station_id<>? "
        "AND status IN ('queued','playing')",
        (now, session_id, station_id),
    )


def start_station(conn: sqlite3.Connection, session_id: int, station_id: int) -> dict:
    station = station_row(conn, station_id)
    if station is None:
        raise LookupError("station not found")
    now = now_iso()
    current = conn.execute(
        "SELECT station_id FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    old_station_id = int(current["station_id"]) if (
        current is not None and current["station_id"] is not None
    ) else None
    if old_station_id == station_id:
        # Re-selecting the active station must not discard its current item or
        # parked queue. Just make sure the session is marked as playing.
        with tx(conn):
            _park_other_station_queue(conn, session_id, station_id, now)
            conn.execute(
                "UPDATE sessions SET state='playing', updated_at=? WHERE id=?",
                (now, session_id),
            )
        if station["work_safe"] == "strict":
            revalidate_work_safe_queues(conn, session_id=session_id, count=10)
        return station_brief(station)
    with tx(conn):
        _park_other_station_queue(conn, session_id, station_id, now)
        if old_station_id is not None and old_station_id != station_id:
            # Park the previous station's queue without deleting it. Returning
            # to that station restores the parked rows below.
            conn.execute(
                "UPDATE queue_items SET status='queued', started_at=NULL, ended_at=NULL, "
                "reason=NULL WHERE session_id=? AND station_id=? "
                "AND status='skipped' AND reason='station switch'",
                (session_id, station_id),
            )
        else:
            # First activation: do not resurrect rows from an unrelated old
            # station that may have the same ID after a deletion/recreate.
            conn.execute(
                "DELETE FROM queue_items WHERE session_id=? AND status='skipped' "
                "AND reason='station switch' AND station_id IS NULL",
                (session_id,),
            )
        conn.execute("DELETE FROM commentary_pending WHERE session_id=?", (session_id,))
        conn.execute(
            "UPDATE sessions SET current_item_id=NULL, station_id=?, state='playing', updated_at=? "
            "WHERE id=?", (station_id, now, session_id),
        )
    fill_station_queue(conn, session_id, 10)
    if station["work_safe"] == "strict":
        revalidate_work_safe_queues(conn, session_id=session_id, count=10)
        try:
            enqueue_safety_candidates(conn, station, limit=8)
        except Exception:
            logger.exception("safety_candidates_enqueue_failed station=%s", station["id"])
    return station_brief(station)


def leave_station(conn: sqlite3.Connection, session_id: int) -> None:
    now = now_iso()
    with tx(conn):
        conn.execute(
            "UPDATE queue_items SET status='skipped', reason='left station', ended_at=? "
            "WHERE session_id=? AND status IN ('queued','playing')",
            (now, session_id),
        )
        conn.execute("DELETE FROM commentary_pending WHERE session_id=?", (session_id,))
        conn.execute(
            "UPDATE sessions SET current_item_id=NULL, position_seconds=0, "
            "station_id=NULL, state='idle', updated_at=? WHERE id=?",
            (now, session_id),
        )


# ---------------------------------------------------------------------------
# Counting / reporting
# ---------------------------------------------------------------------------


def _counts_from_rows(rows) -> dict[str, int]:
    counts = {"safe": 0, "unsafe": 0, "unknown": 0}
    for row in rows:
        status = row["status"] if row["status"] in counts else "unknown"
        counts[status] += int(row["c"])
    return counts


def station_safety(conn: sqlite3.Connection, station) -> dict:
    profile = _load_profile(station)
    clauses, params = _base_clauses(
        profile=profile,
        discovery=int(station["discovery"]),
        work_safe="off",
        recent_ids=(),
    )
    sql = (
        "SELECT COALESCE(t.safety_status, 'unknown') AS status, count(*) AS c "
        "FROM tracks t WHERE " + " AND ".join(clauses) + " GROUP BY status"
    )
    counts = _counts_from_rows(conn.execute(sql, params).fetchall())
    summary = policy_summary(counts)
    summary["classifier_version"] = SAFETY_VERSION
    summary["policy"] = station["work_safe"]
    return summary


def catalog_safety(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """SELECT COALESCE(safety_status, 'unknown') AS status, count(*) AS c
           FROM tracks WHERE available=1 GROUP BY status"""
    ).fetchall()
    counts = _counts_from_rows(rows)
    summary = policy_summary(counts)
    summary["classifier_version"] = SAFETY_VERSION
    summary["lyrics_tracks"] = conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND lyrics_available=1"
    ).fetchone()[0]
    summary["safety_sources"] = {
        (row["safety_source"] or "none"): int(row["c"])
        for row in conn.execute(
            "SELECT safety_source, count(*) c FROM tracks WHERE available=1 "
            "GROUP BY safety_source ORDER BY c DESC"
        ).fetchall()
    }
    summary["enriched_genre_tracks"] = conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND enrichment_source IS NOT NULL"
    ).fetchone()[0]
    summary["enriched_safety_tracks"] = conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND safety_source IN "
        "('manual','lrclib','lyrics_ovh')"
    ).fetchone()[0]
    summary["note"] = (
        "Narrow policy: profanity (shit/fuck) and a short list of racial slurs. "
        "An Explicit tag alone is not evidence; unknown is not safe; strict "
        "excludes unknown. Online lyric evidence is cached."
    )
    return summary


def playlist(conn: sqlite3.Connection, station, count: int = 50) -> dict:
    started = time.monotonic()
    history = conn.execute(
        """SELECT h.track_id, t.artist, t.album
           FROM play_history h JOIN tracks t ON t.id=h.track_id
           WHERE h.station_id=? ORDER BY h.id DESC LIMIT ?""",
        (station["id"], MAX_HISTORY),
    ).fetchall()
    items = select_tracks(
        conn, station, count,
        recent_track_ids={int(h["track_id"]) for h in history},
        recent_artists=[h["artist"] for h in history if h["artist"]][:8],
        recent_albums=[h["album"] for h in history if h["album"]][:4],
        previous_track_id=int(history[0]["track_id"]) if history else None,
    )
    profile = _load_profile(station)
    core = set(profile.get("families", []))
    family_counts: dict[str, int] = {}
    primary_counts: dict[str, int] = {}
    safety_counts = {"safe": 0, "unsafe": 0, "unknown": 0}
    core_count = 0
    primary_core_count = 0
    subgenre_requested = [g.lower() for g in profile.get("subgenres", [])]
    subgenre_matches = 0
    verified_chart_hits = 0
    holiday_count = 0
    for item in items:
        families = {f for f in (item.get("genre_family"), item.get("genre_family2")) if f}
        primary = item.get("genre_family")
        if primary:
            primary_counts[primary] = primary_counts.get(primary, 0) + 1
            if primary in core:
                primary_core_count += 1
        if families & core:
            core_count += 1
        if subgenre_requested:
            raw = (str(item.get("genre") or "") + " " + str(item.get("subgenre") or "")).lower()
            if any(term in raw for term in subgenre_requested):
                subgenre_matches += 1
        if item.get("chart_evidence"):
            verified_chart_hits += 1
        if primary == "holiday" or item.get("genre_family2") == "holiday":
            holiday_count += 1
        for family in families:
            family_counts[family] = family_counts.get(family, 0) + 1
        status = item.get("safety_status") or "unknown"
        safety_counts[status if status in safety_counts else "unknown"] += 1
    # Count chart evidence for the actual selected rows, including ordinary
    # stations. This makes before/after comparisons meaningful without giving
    # every station a chart-hit eligibility gate.
    try:
        uids = [item.get("uid") for item in items if item.get("uid")]
        if uids:
            uid_map = {
                row["uid"]: int(row["id"]) for row in conn.execute(
                    "SELECT id, uid FROM tracks WHERE uid IN ("
                    + ",".join("?" for _ in uids) + ")", uids,
                ).fetchall()
            }
            selected_ids = [uid_map[uid] for uid in uids if uid in uid_map]
            evidence_map = knowledge.evidence_scores(conn, selected_ids)
            verified_chart_hits = sum(
                1 for uid in uids if uid in uid_map and uid_map[uid] in evidence_map
            )
    except Exception:
        # Older databases may not have the research tables yet.
        pass
    unique_artists = len({item.get("artist") for item in items if item.get("artist")})
    unique_albums = len({item.get("album") for item in items if item.get("album")})
    warnings: list[str] = []
    if len(items) < count:
        warnings.append(
            f"Only {len(items)} eligible tracks were found; the station may be small "
            f"or the current work-safe policy may exclude the rest."
        )
    if station["work_safe"] == "strict" and safety_counts["unknown"]:
        warnings.append("Unknown safety tracks are excluded by the strict policy.")
    if station["work_safe"] == "exclude_unsafe" and safety_counts["unknown"]:
        warnings.append(
            f"{safety_counts['unknown']} unknown-safety track(s) are included; "
            "unknown is not verified safe."
        )
    if items and unique_artists < 8:
        warnings.append(
            f"Only {unique_artists} artists match this station/policy; "
            "artist variety is limited."
        )
    if not core and not profile.get("fallback"):
        warnings.append("No genre/artist was recognized; this is a broad library station.")
    knowledge_spec = profile.get("knowledge") or {}
    if knowledge_spec.get("require_verified"):
        available = int(knowledge_spec.get("available_tracks") or 0)
        if available < 10:
            warnings.append(
                f"Only {available} verified {knowledge_spec.get('label') or 'chart'} "
                "match(es) are available for this station's criteria; unrelated "
                "tracks were not substituted."
            )
        elif verified_chart_hits < len(items):
            warnings.append("Some selected tracks lack verified chart evidence.")
    elapsed = (time.monotonic() - started) * 1000
    return {
        "station": station_brief(station),
        "count": len(items),
        "items": items,
        "summary": {
            "unique_tracks": len(items),
            "unique_artists": unique_artists,
            "unique_albums": unique_albums,
            "core_share": round(core_count / len(items), 3) if items else 0.0,
            "identity_share": round(primary_core_count / len(items), 3) if items else 0.0,
            "subgenre_share": round(subgenre_matches / len(items), 3) if subgenre_requested and items else None,
            "verified_chart_hits": verified_chart_hits,
            "holiday_tracks": holiday_count,
            "families": dict(sorted(family_counts.items(), key=lambda item: -item[1])),
            "primary_families": dict(sorted(primary_counts.items(), key=lambda item: -item[1])),
            "safety": safety_counts,
            "selection_ms": round(elapsed, 1),
            "warnings": warnings,
        },
    }
