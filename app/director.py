"""Local musical-identity and similarity evidence for station programming.

This is the M4 compatibility layer. It deliberately does not treat broad genre
membership, mood, energy, shared personnel, or a collaborative relation as
enough to make two artists compatible. Similarity is computed from local catalog
features (families, raw genre/subgenre phrases, era, energy) plus MusicBrainz
influence evidence when it has already been cached. Results are cached in SQLite
with provenance, confidence, method, and version.

The model is local and deterministic; no LLM or network call is made per track or
per playlist pick. Station creation may enqueue artist enrichment separately.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone

from .db import now_iso, tx
from .genres import (
    FAMILY_LABELS,
    FAMILY_SYNONYMS,
    detect_families,
    identity_cluster,
    normalize_text,
)

logger = logging.getLogger("djt.director")

DIRECTOR_VERSION = 16
SIMILARITY_METHOD = "local_music_features_v16"
SIMILARITY_VERSION = 16
SIMILARITY_MAX_AGE_DAYS = 30
SIMILARITY_THRESHOLD = 0.52

# Families that are too broad to establish similarity by themselves. Metal is
# broad as a family, but repeated subgenre phrases such as "nu metal",
# "metalcore", or "post-grunge" remain specific style evidence.
BROAD_FAMILIES = {"rock", "pop", "alternative", "indie", "electronic", "metal", "other"}
# Single-word genre terms that are only broad family labels. Multi-word phrases
# such as "alternative metal" remain useful evidence.
_GENERIC_TOKENS = set(FAMILY_LABELS) | {
    "music", "song", "songs", "band", "artist", "alternative", "indie",
    "contemporary", "general", "miscellaneous", "unknown",
}
_GENERIC_PHRASES = set(_GENERIC_TOKENS) | {
    "alternative rock", "hard rock", "pop rock", "indie rock", "classic rock",
    "rock and roll", "rock n roll", "heavy metal", "punk rock", "pop punk",
    "rap rock", "rap metal", "metal rock", "electronic pop",
    "pop electronic", "contemporary pop", "adult contemporary",
    "alternative and indie", "alternative indie", "hardcore", "heavy",
    # Nationality, location, and decade tags are not musical style. They must
    # not become a shared "specific phrase" just because two artists are from
    # the same country or era.
    "american", "british", "english", "usa", "us", "uk", "canadian",
    "australian", "swedish", "sweden", "german", "irish", "scottish",
    "welsh", "norwegian", "finnish", "japanese", "french", "italian",
    "spanish", "brazilian", "50s", "60s", "70s", "80s", "90s", "00s", "10s",
    "1950s", "1960s", "1970s", "1980s", "1990s", "2000s", "2010s", "2020s",
}


def _parts(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in re.split(r"[;,/|]", value) if part.strip()]


def _load_features(conn: sqlite3.Connection) -> dict[str, dict]:
    """Build weighted local features from catalog tags.

    A single stray tag must not become an artist's identity. Family membership is
    weighted by how many tracks actually carry it, and only families with a
    meaningful primary share can establish compatibility. Raw genre phrases need
    repeated support as well.
    """
    stats = {
        row["artist"]: row
        for row in conn.execute(
            """SELECT artist, count(*) AS n, min(year) AS y0, max(year) AS y1,
                      avg(year) AS yc, avg(energy) AS energy
               FROM tracks
               WHERE available=1 AND artist IS NOT NULL AND trim(artist) <> ''
               GROUP BY artist"""
        ).fetchall()
    }
    features: dict[str, dict] = {
        normalize_text(name): {
            "artist": name,
            "count": int(row["n"] or 0),
            "families": set(),
            "primary_families": set(),
            "dominant_families": set(),
            "specific_families": set(),
            "phrases": set(),
            "specific_phrases": set(),
            "tokens": set(),
            "specific_tokens": set(),
            "year_center": float(row["yc"]) if row["yc"] is not None else None,
            "year_min": row["y0"],
            "year_max": row["y1"],
            "energy": float(row["energy"]) if row["energy"] is not None else None,
            "influences": set(),
            "genres": [],
            "source": "catalog_tags",
        }
        for name, row in stats.items()
    }
    primary_counts: dict[str, dict[str, int]] = {}
    secondary_counts: dict[str, dict[str, int]] = {}
    phrase_counts: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        """SELECT artist, genre, subgenre, genre_family, genre_family2, count(*) AS c
           FROM tracks
           WHERE available=1 AND artist IS NOT NULL AND trim(artist) <> ''
           GROUP BY artist, genre, subgenre, genre_family, genre_family2"""
    ).fetchall():
        key = normalize_text(row["artist"])
        if key not in features:
            continue
        count = int(row["c"] or 0)
        feature = features[key]
        for family in (row["genre_family"], row["genre_family2"]):
            if family:
                feature["families"].add(family)
        if row["genre_family"]:
            primary_counts.setdefault(key, {})
            primary_counts[key][row["genre_family"]] = (
                primary_counts[key].get(row["genre_family"], 0) + count
            )
        if row["genre_family2"]:
            secondary_counts.setdefault(key, {})
            secondary_counts[key][row["genre_family2"]] = (
                secondary_counts[key].get(row["genre_family2"], 0) + count
            )
        for value in (row["genre"], row["subgenre"]):
            for part in _parts(value):
                phrase = normalize_text(part)
                if not phrase:
                    continue
                phrase_counts.setdefault(key, {})
                phrase_counts[key][phrase] = phrase_counts[key].get(phrase, 0) + count

    for key, feature in features.items():
        total = max(1, int(feature["count"]))
        primary = primary_counts.get(key, {})
        primary_threshold = max(1, int(total * 0.30))
        strong = {
            family for family, count in primary.items()
            if count >= primary_threshold and family != "other"
        }
        if not strong and primary:
            strong = {max(primary, key=primary.get)}
        # A strong repeated secondary family is part of the artist's identity;
        # a single stray tag is not. This keeps genre_family2 meaningful without
        # letting one compilation track define the artist.
        secondary = secondary_counts.get(key, {})
        secondary_threshold = max(1, int(total * 0.30))
        strong.update(
            family for family, count in secondary.items()
            if count >= secondary_threshold and family != "other"
        )
        feature["primary_families"] = strong
        combined = dict(primary)
        for family, count in secondary.items():
            combined[family] = combined.get(family, 0) + count
        if combined:
            top = max(combined.values())
            feature["dominant_families"] = {
                family for family, count in combined.items()
                if count == top and family != "other"
            }
        feature["specific_families"] = feature["dominant_families"] - BROAD_FAMILIES
        feature["families"] = set(primary) | set(secondary)
        supported: set[str] = set()
        for phrase, count in phrase_counts.get(key, {}).items():
            if count >= max(2, int(total * 0.05)) and phrase not in _GENERIC_PHRASES:
                supported.add(phrase)
        feature["specific_phrases"] = supported
        feature["phrases"] = supported | {
            phrase for phrase in phrase_counts.get(key, {})
            if count_support(phrase_counts[key][phrase], total)
        }
        tokens: set[str] = set()
        for phrase in supported:
            tokens.update(phrase.split())
        feature["tokens"] = tokens
        feature["specific_tokens"] = tokens - _GENERIC_TOKENS
        feature["genres"] = sorted(supported) or sorted(feature["phrases"])

    # Cached MusicBrainz enrichment adds genres/families and explicit influence
    # evidence. It is still only supporting evidence, not a whitelist.
    for row in conn.execute(
        "SELECT artist_name, genres_json, families_json, moods_json, energy, influences_json "
        "FROM artist_enrichment WHERE status IN ('enriched','reviewed')"
    ).fetchall():
        key = normalize_text(row["artist_name"])
        feature = features.get(key)
        if feature is None:
            feature = {
                "artist": row["artist_name"], "count": 1, "families": set(),
                "primary_families": set(), "dominant_families": set(), "specific_families": set(),
                "phrases": set(), "specific_phrases": set(), "tokens": set(),
                "specific_tokens": set(), "year_center": None, "year_min": None,
                "year_max": None, "energy": None, "influences": set(),
                "genres": [], "source": "enrichment",
            }
            features[key] = feature
        try:
            genres = json.loads(row["genres_json"] or "[]")
        except (TypeError, ValueError):
            genres = []
        for item in genres:
            count = None
            if isinstance(item, dict):
                count = item.get("count")
                item = item.get("name")
            phrase = normalize_text(str(item or ""))
            if not phrase or phrase in _GENERIC_PHRASES:
                continue
            # Enrichment providers occasionally attach a single stray tag
            # ("thrash metal" on a glam band). Require repeated support so one
            # bad tag cannot create a station-wide artist relationship.
            if count is not None:
                try:
                    count = int(count)
                except (TypeError, ValueError):
                    count = None
            if count is not None and count < max(2, int(feature["count"] * 0.05)):
                continue
            feature["specific_phrases"].add(phrase)
            feature["phrases"].add(phrase)
            feature["tokens"].update(phrase.split())
        feature["specific_tokens"] = feature["tokens"] - _GENERIC_TOKENS
        try:
            families = json.loads(row["families_json"] or "[]")
        except (TypeError, ValueError):
            families = []
        family_set = set(feature["families"])
        family_set.update(str(f) for f in families if f in FAMILY_LABELS)
        feature["families"] = family_set
        # Enrichment genres/families are supporting evidence, not a replacement
        # for the artist's dominant catalog identity. If the catalog has no
        # primary family at all, use enrichment as the fallback identity.
        if not feature["primary_families"]:
            feature["primary_families"].update(
                f for f in families if f in FAMILY_LABELS and f != "other"
            )
        if not feature.get("dominant_families"):
            feature["dominant_families"] = set(feature["primary_families"])
        feature["specific_families"] = feature["dominant_families"] - BROAD_FAMILIES
        try:
            influences = json.loads(row["influences_json"] or "[]")
        except (TypeError, ValueError):
            influences = []
        for item in influences:
            if isinstance(item, dict):
                item = item.get("name")
            if item:
                feature["influences"].add(normalize_text(str(item)))
        if row["energy"] is not None:
            feature["energy"] = float(row["energy"])
        if feature["count"] == 0:
            feature["count"] = 1
    return features


def count_support(count: int, total: int) -> bool:
    return count >= max(1, int(total * 0.05))


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _score_features(a: dict, b: dict) -> dict:
    shared_families = a["families"] & b["families"]
    shared_dominant = a["dominant_families"] & b["dominant_families"]
    shared_primary = a["primary_families"] & b["primary_families"]
    shared_specific = a["specific_families"] & b["specific_families"]
    shared_phrases = a["specific_phrases"] & b["specific_phrases"]
    shared_tokens = a["specific_tokens"] & b["specific_tokens"]
    seed_clusters = {
        identity_cluster(family) for family in a["families"] if identity_cluster(family)
    }
    candidate_source = b["dominant_families"] or b["primary_families"]
    candidate_clusters = {
        identity_cluster(family) for family in candidate_source if identity_cluster(family)
    }
    identity_compatible = bool(
        seed_clusters and candidate_clusters and candidate_clusters <= seed_clusters
    )
    # A shared specific style phrase is direct evidence, including phrases that
    # map only to a broad family ("nu metal", "metalcore", "post-grunge").
    # Broad family membership alone is still not enough.
    # Shared specific phrases already exclude generic family labels and
    # nationality/decade tags. They are the evidence that lets two post-grunge
    # or two nu-metal artists relate even though their only shared family is
    # the broad Metal family.
    shared_style_phrases = {
        phrase for phrase in shared_phrases if identity_compatible
    }
    # One-sided phrase-family bridging covers tags like "blues rock" on one
    # artist and a plain Blues family on the other. It deliberately excludes
    # broad families so "nu metal" cannot bridge every metal act together.
    phrase_family_matches: list[dict] = []
    seen_phrase_families: set[tuple[str, str]] = set()
    for source, other in ((a, b), (b, a)):
        for phrase in source.get("specific_phrases", set()):
            families = set(detect_families(phrase)) - BROAD_FAMILIES
            if not families:
                continue
            if int(other.get("count") or 0) < 3:
                # One-track compilation and featured-artist credits are too
                # weak to establish a station-wide relationship.
                continue
            overlap = families & set(other.get("primary_families", set()))
            for family in sorted(overlap):
                marker = (phrase, family)
                if marker in seen_phrase_families:
                    continue
                seen_phrase_families.add(marker)
                if not identity_compatible:
                    continue
                phrase_family_matches.append({
                    "phrase": phrase, "family": family,
                    "source_artist": source.get("artist"),
                })
    phrase_family_evidence = bool(phrase_family_matches)
    influence = bool(
        (b["artist"].lower() in {n for n in a["influences"]})
        or (a["artist"].lower() in {n for n in b["influences"]})
    )
    era_gap = None
    if a["year_center"] is not None and b["year_center"] is not None:
        era_gap = abs(float(a["year_center"]) - float(b["year_center"]))
        era_score = max(0.0, 1.0 - era_gap / 35.0)
    else:
        era_score = 0.0
    energy_gap = None
    if a["energy"] is not None and b["energy"] is not None:
        energy_gap = abs(float(a["energy"]) - float(b["energy"]))
        energy_score = max(0.0, 1.0 - energy_gap / 0.8)
    else:
        energy_score = 0.0

    score = 0.0
    # Shared specific family (punk, blues, jazz, ...) is the primary
    # musical-identity evidence. Broad rock/pop/alternative/metal membership
    # alone is intentionally not sufficient.
    if shared_specific:
        score += 0.55
    if shared_style_phrases:
        # Repeated specific style phrases are meaningful lineage even when the
        # family is broad (nu metal, metalcore, post-grunge, skate punk).
        score += 0.55
    if phrase_family_evidence:
        score += 0.55
    score += 0.10 * min(1.0, len(shared_style_phrases) / 3.0)
    score += 0.10 * _jaccard(a["specific_tokens"], b["specific_tokens"])
    score += 0.10 * era_score
    score += 0.05 * energy_score
    if influence:
        score += 0.45
    if not shared_specific and not shared_style_phrases and not influence and not phrase_family_evidence:
        # Culture/era/mood can never make a broad-family-only relation positive.
        score = min(score, 0.20)
    score = round(min(1.0, score), 4)
    evidence = {
        "shared_families": sorted(shared_families),
        "shared_dominant_families": sorted(shared_dominant),
        "shared_specific_families": sorted(shared_specific),
        "shared_genre_phrases": sorted(shared_style_phrases)[:12],
        "shared_specific_terms": sorted(shared_tokens)[:12],
        "phrase_family_matches": phrase_family_matches[:8],
        "identity_compatible": identity_compatible,
        "era_gap_years": round(era_gap, 1) if era_gap is not None else None,
        "energy_gap": round(energy_gap, 3) if energy_gap is not None else None,
        "influence": influence,
        "broad_family_only": (
            not (shared_specific or shared_style_phrases or influence or phrase_family_evidence)
            or (not identity_compatible and not influence)
        ),
        "note": (
            "Shared personnel/collaboration and broad family membership are not used "
            "as positive similarity evidence."
        ),
    }
    confidence = 0.54 + (0.12 if shared_specific else 0.0) + (
        0.08 if shared_style_phrases else 0.0
    ) + (0.08 if phrase_family_evidence else 0.0) + (0.12 if influence else 0.0)
    if evidence["broad_family_only"]:
        confidence = min(confidence, 0.35)
    return {
        "score": score,
        "confidence": round(min(0.96, confidence), 3),
        "evidence": evidence,
        "accepted": bool(
            (identity_compatible or influence)
            and score >= SIMILARITY_THRESHOLD
            and (shared_specific or shared_style_phrases or influence or phrase_family_evidence)
        ),
    }


def _cache_fresh(row) -> bool:
    try:
        stamp = datetime.fromisoformat(row["updated_at"])
        age = datetime.now(timezone.utc) - stamp
        return age.days < SIMILARITY_MAX_AGE_DAYS
    except (TypeError, ValueError):
        return False


def _cached(conn: sqlite3.Connection, artist_key: str, limit: int) -> list[dict] | None:
    rows = conn.execute(
        "SELECT * FROM artist_similarity WHERE artist_key=? AND version>=? "
        "ORDER BY score DESC LIMIT ?",
        (artist_key, SIMILARITY_VERSION, limit),
    ).fetchall()
    if not rows:
        return None
    if not all(_cache_fresh(row) for row in rows[:1]):
        return None
    enriched = conn.execute(
        "SELECT updated_at FROM artist_enrichment WHERE artist_key=?", (artist_key,)
    ).fetchone()
    if enriched is not None and str(enriched["updated_at"] or "") >= str(rows[0]["updated_at"] or ""):
        return None
    return [
        {
            "name": row["similar_name"],
            "score": float(row["score"]),
            "confidence": float(row["confidence"]),
            "evidence": json.loads(row["evidence_json"] or "{}"),
        }
        for row in rows
    ]


def _store(conn: sqlite3.Connection, artist_key: str, matches: list[dict]) -> None:
    now = now_iso()
    with tx(conn):
        conn.execute("DELETE FROM artist_similarity WHERE artist_key=?", (artist_key,))
        for match in matches:
            conn.execute(
                """INSERT INTO artist_similarity(
                       artist_key, similar_key, similar_name, score, confidence,
                       evidence_json, method, version, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    artist_key,
                    normalize_text(match["name"]),
                    match["name"],
                    float(match["score"]),
                    float(match["confidence"]),
                    json.dumps(match["evidence"], ensure_ascii=False),
                    SIMILARITY_METHOD,
                    SIMILARITY_VERSION,
                    now,
                ),
            )


def similar_artists(
    conn: sqlite3.Connection,
    names: list[str],
    *,
    discovery: int = 0,
    limit: int | None = None,
) -> list[dict]:
    """Return accepted similar artists with cached provenance.

    The cache is per seed artist and refreshed after 30 days. A missing cache is
    computed from the local catalog feature model; it never invokes the network.
    """
    seeds = [n for n in dict.fromkeys(names) if n]
    if not seeds:
        return []
    discovery = max(0, min(3, int(discovery)))
    limit = limit or {0: 10, 1: 16, 2: 24, 3: 32}[discovery]
    threshold = {0: 0.52, 1: 0.50, 2: 0.47, 3: 0.44}[discovery]
    features = _load_features(conn)
    per_seed: list[list[dict]] = []
    for name in seeds:
        seed_key = normalize_text(name)
        seed = features.get(seed_key)
        if seed is None:
            continue
        cached = _cached(conn, seed_key, limit * 2)
        if cached is not None:
            matches = cached
        else:
            matches = []
            for key, candidate in features.items():
                if key == seed_key:
                    continue
                scored = _score_features(seed, candidate)
                if not scored["accepted"]:
                    continue
                if scored["score"] < threshold:
                    continue
                matches.append({
                    "name": candidate["artist"],
                    "score": scored["score"],
                    "confidence": scored["confidence"],
                    "evidence": scored["evidence"],
                })
            matches.sort(key=lambda item: (-item["score"], item["name"].lower()))
            matches = matches[: max(limit * 2, 40)]
            _store(conn, seed_key, matches)
        per_seed.append([
            match for match in matches
            if normalize_text(match["name"]) != seed_key
        ])
    # Multi-artist stations must not let one seed's large high-confidence
    # neighbourhood crowd out another seed entirely. Reserve a fair share per
    # seed, then fill remaining slots by score.
    ordered: list[dict] = []
    seen: set[str] = set()
    quota = max(1, int(limit / max(1, len(per_seed))) if per_seed else limit)
    for matches in per_seed:
        taken = 0
        for match in matches:
            key = normalize_text(match["name"])
            if key in seen:
                continue
            seen.add(key)
            ordered.append(match)
            taken += 1
            if taken >= quota:
                break
    remainder = []
    for matches in per_seed:
        for match in matches:
            key = normalize_text(match["name"])
            if key in seen:
                continue
            remainder.append(match)
    remainder.sort(key=lambda item: (-item["score"], item["name"].lower()))
    for match in remainder:
        if len(ordered) >= limit:
            break
        ordered.append(match)
        seen.add(normalize_text(match["name"]))
    ordered.sort(key=lambda item: (-item["score"], item["name"].lower()))
    return ordered[:limit]


def explain_similarity(conn: sqlite3.Connection, artist: str, candidate: str) -> dict:
    features = _load_features(conn)
    a = features.get(normalize_text(artist))
    b = features.get(normalize_text(candidate))
    if a is None or b is None:
        return {
            "artist": artist,
            "candidate": candidate,
            "accepted": False,
            "score": 0.0,
            "confidence": 0.0,
            "reason": "artist not found in the available catalog",
            "method": SIMILARITY_METHOD,
            "version": SIMILARITY_VERSION,
        }
    result = _score_features(a, b)
    return {
        "artist": a["artist"],
        "candidate": b["artist"],
        "accepted": result["accepted"],
        "score": result["score"],
        "confidence": result["confidence"],
        "evidence": result["evidence"],
        "method": SIMILARITY_METHOD,
        "version": SIMILARITY_VERSION,
    }
