"""Deterministic genre-family mapping.

The library has ~1,080 raw genre strings. Station selection needs stable,
coarse families so a "90s alternative rock" station does not drift into jazz or
holiday music just because a tag says "Alternative". This module is pure data +
normalization; it has no I/O and is safe to call from the scanner, API, and
selection engine.

A track gets a primary and an optional secondary family. "Alternative Rock"
becomes ("alternative", "rock"); "Classic Rock" becomes ("rock", None).
"""
from __future__ import annotations

import re
import unicodedata

FAMILY_LABELS = {
    "rock": "Rock",
    "alternative": "Alternative",
    "indie": "Indie",
    "metal": "Metal",
    "punk": "Punk",
    "pop": "Pop",
    "hiphop": "Hip-hop",
    "rnb": "R&B",
    "soul": "Soul / Funk",
    "electronic": "Electronic",
    "jazz": "Jazz",
    "classical": "Classical",
    "folk": "Folk / Acoustic",
    "country": "Country",
    "blues": "Blues",
    "reggae": "Reggae / Ska",
    "world": "World",
    "soundtrack": "Soundtrack",
    "holiday": "Holiday",
    "newage": "New Age",
    "spoken": "Spoken Word",
    "other": "Other",
}

# More specific families are preferred when two synonyms are equally long.
FAMILY_PRIORITY = {
    "alternative": 20,
    "indie": 19,
    "metal": 18,
    "punk": 17,
    "rock": 16,
    "hiphop": 15,
    "rnb": 14,
    "soul": 13,
    "electronic": 12,
    "jazz": 11,
    "classical": 10,
    "folk": 9,
    "country": 8,
    "blues": 7,
    "reggae": 6,
    "world": 5,
    "soundtrack": 4,
    "holiday": 3,
    "newage": 2,
    "spoken": 1,
    "pop": 0,
    "other": -1,
}

FAMILY_SYNONYMS: dict[str, list[str]] = {
    "rock": [
        "classic rock", "hard rock", "soft rock", "garage rock", "psychedelic rock",
        "progressive rock", "prog rock", "southern rock", "glam rock", "surf rock",
        "rock and roll", "rock n roll", "rockabilly", "arena rock", "album rock",
        "blues rock", "country rock", "folk rock", "pop rock", "rock",
    ],
    "alternative": [
        "alternative rock", "alternative metal", "alternative", "alt rock", "alt",
        "grunge", "shoegaze", "post punk", "new wave", "emo", "math rock",
        "post rock", "dream pop", "noise rock", "college rock",
    ],
    "indie": [
        "indie rock", "indie pop", "indie folk", "indie", "lo fi indie",
        "bedroom pop", "chamber pop",
    ],
    "metal": [
        "heavy metal", "death metal", "black metal", "thrash metal", "speed metal",
        "doom metal", "nu metal", "metalcore", "deathcore", "power metal",
        "symphonic metal", "gothic metal", "industrial metal", "metal",
    ],
    "punk": [
        "pop punk", "hardcore punk", "punk rock", "ska punk", "punk", "hardcore",
        "post hardcore", "street punk", "oi",
    ],
    "pop": [
        "synth pop", "synthpop", "electro pop", "electropop", "dream pop",
        "chamber pop", "power pop", "k pop", "j pop", "city pop", "dance pop",
        "teen pop", "art pop", "pop", "poppy", "poppier", "poppiest",
    ],
    "hiphop": [
        "hip hop", "hiphop", "rap", "trap", "boom bap", "grime", "drill",
        "cloud rap", "gangsta rap", "conscious hip hop", "east coast hip hop",
        "west coast hip hop",
    ],
    "rnb": [
        "r and b", "rnb", "rhythm and blues", "contemporary r and b", "neo soul",
        "new jack swing", "quiet storm",
    ],
    "soul": [
        "soul", "funk", "motown", "gospel", "disco", "boogie", "northern soul",
        "southern soul", "psychedelic soul",
    ],
    "electronic": [
        "electronic", "electronica", "edm", "house", "deep house", "tech house",
        "techno", "trance", "dubstep", "drum and bass", "drum n bass", "dnb",
        "jungle", "idm", "synthwave", "ambient", "downtempo", "trip hop",
        "chillout", "chill out", "lo fi", "lofi", "big beat", "breakbeat",
        "electro", "industrial", "ebm", "vaporwave", "future bass",
    ],
    "jazz": [
        "smooth jazz", "acid jazz", "gypsy jazz", "jazz fusion", "fusion",
        "bebop", "bop", "swing", "big band", "cool jazz", "free jazz",
        "jazz",
    ],
    "classical": [
        "classical", "orchestral", "baroque", "romantic", "opera", "chamber",
        "choral", "symphony", "piano",
    ],
    "folk": [
        "singer songwriter", "singer-songwriter", "acoustic", "americana",
        "bluegrass", "celtic", "folk", "traditional", "old time",
    ],
    "country": [
        "alt country", "outlaw country", "country rock", "country pop",
        "country",
    ],
    "blues": [
        "delta blues", "chicago blues", "electric blues", "blues rock", "blues",
    ],
    "reggae": [
        "reggae", "dub", "dancehall", "rocksteady", "ska", "roots reggae",
    ],
    "world": [
        "world", "latin", "latin pop", "afrobeat", "afro", "flamenco",
        "bossa nova", "salsa", "reggaeton", "kizomba", "highlife", "soca",
        "calypso", "bollywood", "desi", "arabic", "klezmer", "fado",
    ],
    "soundtrack": [
        "soundtrack", "original score", "score", "musical", "film score",
        "video game", "tv theme",
    ],
    "holiday": [
        "christmas", "holiday", "xmas", "chanukah", "hanukkah", "festive",
    ],
    "newage": [
        "new age", "meditation", "relaxation", "nature sounds", "healing",
    ],
    "spoken": [
        "spoken word", "comedy", "audiobook", "poetry", "speech",
    ],
}

# Symmetric compatibility weights for station expansion. The values are
# deliberately conservative: discovery 0 never uses this table.
COMPAT: dict[frozenset[str], float] = {
    frozenset(("rock", "alternative")): 0.95,
    frozenset(("rock", "indie")): 0.90,
    frozenset(("rock", "punk")): 0.80,
    frozenset(("rock", "metal")): 0.60,
    frozenset(("rock", "pop")): 0.72,
    frozenset(("rock", "country")): 0.50,
    frozenset(("rock", "blues")): 0.65,
    frozenset(("rock", "folk")): 0.55,
    frozenset(("rock", "soul")): 0.40,
    frozenset(("rock", "soundtrack")): 0.35,
    frozenset(("alternative", "indie")): 0.95,
    frozenset(("alternative", "punk")): 0.82,
    frozenset(("alternative", "metal")): 0.55,
    frozenset(("alternative", "pop")): 0.60,
    frozenset(("alternative", "electronic")): 0.58,
    frozenset(("alternative", "folk")): 0.55,
    frozenset(("indie", "folk")): 0.80,
    frozenset(("indie", "pop")): 0.75,
    frozenset(("indie", "electronic")): 0.55,
    frozenset(("metal", "punk")): 0.60,
    frozenset(("metal", "electronic")): 0.50,
    frozenset(("metal", "rock")): 0.60,
    frozenset(("punk", "pop")): 0.55,
    frozenset(("pop", "electronic")): 0.82,
    frozenset(("pop", "rnb")): 0.82,
    frozenset(("pop", "soul")): 0.72,
    frozenset(("pop", "hiphop")): 0.65,
    frozenset(("pop", "country")): 0.55,
    frozenset(("pop", "holiday")): 0.60,
    frozenset(("hiphop", "rnb")): 0.85,
    frozenset(("hiphop", "soul")): 0.68,
    frozenset(("hiphop", "electronic")): 0.62,
    frozenset(("hiphop", "world")): 0.52,
    frozenset(("rnb", "soul")): 0.92,
    frozenset(("rnb", "jazz")): 0.60,
    frozenset(("soul", "jazz")): 0.78,
    frozenset(("jazz", "blues")): 0.72,
    frozenset(("jazz", "classical")): 0.50,
    frozenset(("jazz", "folk")): 0.50,
    frozenset(("jazz", "world")): 0.45,
    frozenset(("electronic", "newage")): 0.65,
    frozenset(("folk", "country")): 0.85,
    frozenset(("folk", "blues")): 0.55,
    frozenset(("folk", "world")): 0.50,
    frozenset(("country", "blues")): 0.50,
    frozenset(("country", "soul")): 0.40,
    frozenset(("classical", "soundtrack")): 0.85,
    frozenset(("classical", "newage")): 0.55,
    frozenset(("reggae", "world")): 0.65,
    frozenset(("reggae", "soul")): 0.55,
    frozenset(("world", "electronic")): 0.45,
    frozenset(("holiday", "soul")): 0.45,
    frozenset(("soundtrack", "pop")): 0.45,
    frozenset(("newage", "folk")): 0.40,
}

MOOD_KEYWORDS: dict[str, list[str]] = {
    "chill": ["chill", "chilled", "relax", "relaxed", "relaxing", "calm", "mellow",
              "laid back", "laidback", "easy", "downtempo", "ambient", "soothing"],
    "focus": ["focus", "concentrate", "concentration", "study", "studying",
              "instrumental", "background", "work music"],
    "upbeat": ["upbeat", "happy", "feel good", "feelgood", "sunny", "bright",
               "energetic", "fun", "party", "dance", "dancing"],
    "workout": ["workout", "gym", "running", "run", "training", "exercise",
                "high energy", "power"],
    "moody": ["moody", "dark", "brooding", "atmospheric", "nocturnal",
              "melancholy", "melancholic", "sad", "rainy", "rain"],
    "romantic": ["romantic", "romance", "love", "date night", "intimate",
                 "slow jam", "sensual"],
    "driving": ["driving", "road trip", "roadtrip", "highway", "cruising",
                "drive"],
    "latenight": ["late night", "latenight", "after hours", "afterhours",
                  "midnight", "night"],
    "sunday": ["sunday", "sunday morning", "morning", "breakfast", "coffee",
               "brunch"],
    "acoustic": ["acoustic", "unplugged", "stripped", "organic"],
    "industrial": ["industrial", "gritty", "mechanical", "cold wave"],
    "dreamy": ["dreamy", "dream", "ethereal", "spacey", "shoegaze"],
    "funky": ["funky", "funk", "groove", "groovy", "boogie"],
}

# Musical identity clusters are deliberately conservative. They are used as a
# hard compatibility gate for mood-only stations and for limiting discovery
# expansion; they are not a claim that every artist in a cluster is similar.
IDENTITY_CLUSTERS: dict[str, set[str]] = {
    "rock": {"rock", "alternative", "indie", "punk"},
    "metal": {"metal"},
    "pop": {"pop", "soul", "rnb"},
    "hiphop": {"hiphop"},
    "jazz": {"jazz", "blues"},
    "folk": {"folk", "country"},
    "electronic": {"electronic", "newage"},
    "classical": {"classical"},
    "world": {"world", "reggae"},
    "soundtrack": {"soundtrack"},
    "spoken": {"spoken"},
    "holiday": {"holiday"},
    "other": {"other"},
}


def identity_cluster(family: str | None) -> str | None:
    for cluster, families in IDENTITY_CLUSTERS.items():
        if family in families:
            return cluster
    return None


def same_identity(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return identity_cluster(a) == identity_cluster(b)


# Mood-only stations need a coherent palette. The M3 mood\u2192family map was too
# broad: "upbeat" could mix 1950s crooners with rap, metal, and world music.
# These palettes are the station identity; mood/energy then only ranks inside
# that identity.
MOOD_IDENTITY_FAMILIES: dict[str, list[str]] = {
    "chill": ["jazz", "soul", "folk"],
    "focus": ["jazz", "classical", "electronic"],
    "upbeat": ["pop", "rock", "soul"],
    "workout": ["rock", "electronic"],
    "moody": ["alternative", "metal", "electronic"],
    "romantic": ["rnb", "soul", "jazz"],
    "driving": ["rock", "alternative", "country"],
    "latenight": ["jazz", "soul", "electronic"],
    "sunday": ["folk", "jazz", "soul"],
    "acoustic": ["folk", "country"],
    "industrial": ["metal", "electronic", "alternative"],
    "dreamy": ["alternative", "indie", "electronic"],
    "funky": ["soul", "rnb", "hiphop"],
}


def mood_identity_families(moods: list[str] | set[str]) -> list[str]:
    families: list[str] = []
    for mood in moods:
        for family in MOOD_IDENTITY_FAMILIES.get(mood, []):
            if family in FAMILY_LABELS and family not in families:
                families.append(family)
    return families


MOOD_FAMILIES: dict[str, list[str]] = {
    "chill": ["ambient", "electronic", "jazz", "soul", "folk", "classical", "newage", "pop"],
    "focus": ["ambient", "electronic", "classical", "jazz", "newage", "soundtrack"],
    "upbeat": ["pop", "electronic", "soul", "rock", "punk", "hiphop", "world"],
    "workout": ["rock", "metal", "electronic", "hiphop", "punk", "pop"],
    "moody": ["alternative", "indie", "metal", "electronic", "trip hop", "folk"],
    "romantic": ["rnb", "soul", "pop", "jazz", "world"],
    "driving": ["rock", "alternative", "country", "indie", "pop", "electronic"],
    "latenight": ["electronic", "jazz", "rnb", "soul", "trip hop", "ambient"],
    "sunday": ["folk", "acoustic", "jazz", "soul", "classical", "country"],
    "acoustic": ["folk", "acoustic", "country", "indie", "soul"],
    "industrial": ["metal", "electronic", "alternative", "industrial"],
    "dreamy": ["alternative", "indie", "electronic", "ambient", "shoegaze"],
    "funky": ["soul", "funk", "rnb", "hiphop", "electronic", "jazz"],
}

# Mood families are validated against real families; "trip hop", "acoustic",
# "shoegaze", and "funk" above are aliases intentionally kept readable and are
# normalized here.
_ALIASES = {
    "trip hop": "electronic",
    "ambient": "electronic",
    "acoustic": "folk",
    "shoegaze": "alternative",
    "funk": "soul",
    "industrial": "electronic",
}

_SYNONYM_LIST: list[tuple[str, str, int]] = []
for _family, _syns in FAMILY_SYNONYMS.items():
    for _syn in _syns:
        _SYNONYM_LIST.append((_family, _syn.lower(), len(_syn)))
# Longest synonym first; family priority breaks ties deterministically.
_SYNONYM_LIST.sort(key=lambda item: (-item[2], -FAMILY_PRIORITY.get(item[0], 0), item[1]))

# Fast lookup structures: token lookup for one-word synonyms and a small phrase
# list for multi-word synonyms. This keeps full-catalog genre mapping to a few
# seconds instead of re-running hundreds of regexes per track.
_SINGLE_LOOKUP: dict[str, list[tuple[int, int, str]]] = {}
_PHRASE_LOOKUP: list[tuple[str, int, int, str]] = []
for _family, _syn, _length in _SYNONYM_LIST:
    _priority = FAMILY_PRIORITY.get(_family, 0)
    if " " in _syn:
        _PHRASE_LOOKUP.append((_syn, _length, _priority, _family))
    else:
        _SINGLE_LOOKUP.setdefault(_syn, []).append((_length, _priority, _family))


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _families_for(text: str) -> list[str]:
    norm = normalize_text(text)
    if not norm:
        return []
    found: list[tuple[int, int, str]] = []
    for token in set(norm.split()):
        for length, priority, family in _SINGLE_LOOKUP.get(token, ()):
            found.append((length, priority, family))
    padded = f" {norm} "
    for synonym, length, priority, family in _PHRASE_LOOKUP:
        if f" {synonym} " in padded:
            found.append((length, priority, family))
    found.sort(reverse=True)
    families: list[str] = []
    for _length, _priority, family in found:
        if family not in families:
            families.append(family)
        if len(families) >= 3:
            break
    return families


def genre_families(genre: str | None) -> tuple[str, str | None]:
    """Return (primary, secondary) families for a raw genre string."""
    families = _families_for(genre or "")
    if not families:
        return ("other", None)
    return (families[0], families[1] if len(families) > 1 else None)


def detect_families(text: str | None) -> list[str]:
    """Families mentioned in free text, best match first."""
    return _families_for(text or "")


def family_compat(a: str, b: str) -> float:
    if a == b:
        return 1.0
    return COMPAT.get(frozenset((a, b)), 0.15)


def adjacent_families(core: list[str] | set[str], *, threshold: float = 0.60,
                      limit: int = 8, exclude: set[str] | None = None) -> dict[str, float]:
    """Families compatible with the core, weighted by the best pair."""
    core_set = set(core)
    excluded = set(exclude or ())
    scores: dict[str, float] = {}
    for family in FAMILY_LABELS:
        if family in core_set or family in excluded or family == "other":
            continue
        best = max((family_compat(family, c) for c in core_set), default=0.0)
        if best >= threshold:
            scores[family] = round(best, 3)
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return dict(ordered[:limit])


def mood_families(moods: list[str] | set[str]) -> list[str]:
    families: list[str] = []
    for mood in moods:
        for raw in MOOD_FAMILIES.get(mood, []):
            family = _ALIASES.get(raw, raw)
            if family in FAMILY_LABELS and family not in families:
                families.append(family)
    return families


def detect_moods(text: str | None) -> list[str]:
    norm = normalize_text(text)
    if not norm:
        return []
    found: list[str] = []
    for mood, keywords in MOOD_KEYWORDS.items():
        for keyword in keywords:
            if re.search(rf"\b{re.escape(keyword)}\b", norm):
                found.append(mood)
                break
    return found


def family_label(family: str) -> str:
    return FAMILY_LABELS.get(family, family.title())
