"""Narrow, deterministic work-safe classifier.

Policy (deliberately narrow):
- profanity: shit / fuck and their common compounds and inflections
- racial slurs: a short, explicit list
- nothing else (no sexual, violent, drug, political, or "mature" categories)

Safety states are three-valued:
- ``unsafe``  : a prohibited term found in metadata or matched lyrics
- ``safe``    : lyrics were present/matched and contained no prohibited term,
                or an instrumental/authoritative override establishes it
- ``unknown`` : evidence is insufficient

An Explicit tag is NOT sufficient evidence that a recording violates this
policy, and a clean tag is NOT proof that it is safe. Tags alone are unknown.

Unknown is never silently treated as safe. Work-safe policies are explicit:
``off``, ``exclude_unsafe`` (unknown included, reported), and ``strict``
(only verified safe).

The classifier works on normalized text with leetspeak/wildcard/separator
variants. It intentionally does not use a compact "remove all separators" match,
which causes false positives (e.g. "class hit"). The regexes require word
boundaries and only allow separators/wildcards *between* the letters of a term.
"""
from __future__ import annotations

import logging
import re
import unicodedata

logger = logging.getLogger("djt.safety")

SAFETY_VERSION = 3
STATUSES = ("safe", "unsafe", "unknown")
POLICIES = ("off", "exclude_unsafe", "strict")
POLICY_LABELS = {
    "off": "OFF",
    "exclude_unsafe": (
        "Legacy: known unsafe excluded, unknown included "
        "(not fully work-safe)"
    ),
    "strict": "ON (verified safe only)",
}

# Normalization maps common leetspeak and separator substitutions. The regexes
# then allow `[\W_]*` between letters, so "f.u.c.k", "f u c k", "f*ck", "sh!t",
# and "n1gg3r" all normalize to a form the patterns can recognize.
_LEET = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t",
    "8": "b", "9": "g", "@": "a", "$": "s", "!": "i", "|": "i",
    "€": "e", "£": "l",
})

# ---------------------------------------------------------------------------
# Pattern construction
# ---------------------------------------------------------------------------


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().translate(_LEET)
    text = text.replace("&", " and ")
    # Keep '*' (wildcard) and alphanumerics; everything else becomes a separator.
    text = re.sub(r"[^a-z0-9*]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _letters(term: str) -> str:
    """Regex for a normalized term allowing separators/wildcards between letters.

    The separator class excludes `*` so a wildcard can stand in for a letter
    ("f*ck", "sh*t", "n*gger") instead of being swallowed as punctuation.
    """
    parts = [rf"(?:{re.escape(ch)}|\*)+" for ch in term]
    return r"[^a-z0-9*]*".join(parts)


def _term_pattern(term: str, *, prefixes: tuple[str, ...] = (),
                  suffixes: tuple[str, ...] = ()) -> re.Pattern:
    prefix = ""
    if prefixes:
        prefix = r"(?:(?:" + "|".join(re.escape(p) for p in prefixes) + r")[^a-z0-9*]*)?"
    suffix = ""
    if suffixes:
        suffix = r"(?:[^a-z0-9*]*(?:" + "|".join(re.escape(s) for s in suffixes) + r"))?"
    return re.compile(rf"\b{prefix}{_letters(term)}{suffix}\b", re.IGNORECASE)


_PROFANITY_PATTERNS = [
    _term_pattern("shit", prefixes=("bull", "horse", "dip", "bat", "ape"),
                  suffixes=("ty", "s", "ting", "ted", "head", "hole", "stain",
                            "show", "load", "storm")),
    _term_pattern("fuck", prefixes=("mother", "cluster", "goat"),
                  suffixes=("er", "ers", "ing", "ed", "s", "face", "head",
                            "wit", "tard")),
    # Common shortened/asterisked write-outs.
    re.compile(r"\bf[\W_]*c[\W_]*k\b", re.IGNORECASE),
    re.compile(r"\bs[\W_]*h[\W_]*t\b", re.IGNORECASE),
]

# Brief, deliberately narrow list of recognizable racial slurs. Variants with
# -er/-a endings, leetspeak, and separators are covered by _letters(). This is
# not a general profanity list.
_SLUR_TERMS = (
    ("nigger", ()),
    ("nigga", ()),
    ("nigrah", ()),
    ("nigguh", ()),
    ("nignog", ()),
    ("chink", ("s",)),
    ("spic", ("s",)),
    ("kike", ("s",)),
    ("wetback", ("s",)),
    ("gook", ("s",)),
    ("coon", ("s",)),
    ("raghead", ("s",)),
    ("towelhead", ("s",)),
    ("paki", ("s",)),
    ("darkie", ("s",)),
    ("darky", ("ies", "s")),
    ("injun", ("s",)),
    ("squaw", ("s",)),
    ("redskin", ("s",)),
    ("halfbreed", ("s",)),
    ("mulatto", ("s", "es")),
)
_SLUR_PATTERNS = [
    _term_pattern(term, suffixes=suffixes) for term, suffixes in _SLUR_TERMS
]

# One combined regex per category is much faster than looping over ~30
# patterns for every catalog row while preserving the same boundaries.
_PROFANITY_RE = re.compile(
    "|".join(f"(?:{pattern.pattern})" for pattern in _PROFANITY_PATTERNS),
    re.IGNORECASE,
)
_SLUR_RE = re.compile(
    "|".join(f"(?:{pattern.pattern})" for pattern in _SLUR_PATTERNS),
    re.IGNORECASE,
)

_PROFANITY_CATEGORY = "profanity"
_SLUR_CATEGORY = "slur"


def contains_prohibited(text: str | None) -> str | None:
    """Return 'profanity', 'slur', or None for the given text."""
    normalized = normalize_text(text)
    if not normalized:
        return None
    if _SLUR_RE.search(normalized):
        return _SLUR_CATEGORY
    if _PROFANITY_RE.search(normalized):
        return _PROFANITY_CATEGORY
    return None


def classify_track(
    title: str | None,
    artist: str | None,
    album: str | None,
    lyrics: str | None,
    explicit_tag: int | None,
) -> tuple[str, str, bool]:
    """Return (status, reason, lyrics_available).

    The reason is a category, never the offending word, so logs and API payloads
    do not echo slurs back to clients.
    """
    lyrics_available = bool(lyrics and lyrics.strip())
    try:
        metadata = " ".join(part for part in (title, artist, album) if part)
        category = contains_prohibited(metadata)
        if category:
            return ("unsafe", category, lyrics_available)
        if lyrics_available:
            category = contains_prohibited(lyrics)
            if category:
                return ("unsafe", category, True)
            return ("safe", "lyrics_clean", True)
        # A tag is not evidence for this narrow policy. Keep the distinction so
        # the API can explain why the recording is still unknown.
        if explicit_tag == 1:
            return ("unknown", "explicit_tag_only", False)
        if explicit_tag == 0:
            return ("unknown", "clean_tag_only", False)
        return ("unknown", "no_evidence", False)
    except Exception:
        # Classification failure must never stop the scanner or playback.
        logger.exception("safety_classification_failed")
        return ("unknown", "classification_error", lyrics_available)


def policy_sql(policy: str, alias: str = "t") -> tuple[str, list]:
    """SQL predicate for a work-safe policy. NULL safety is unknown."""
    if policy == "off":
        return ("1=1", [])
    if policy == "exclude_unsafe":
        return (f"COALESCE({alias}.safety_status, 'unknown') <> 'unsafe'", [])
    if policy == "strict":
        return (f"COALESCE({alias}.safety_status, 'unknown') = 'safe'", [])
    raise ValueError(f"unknown work-safe policy: {policy}")


def validate_policy(policy: str | None) -> str:
    value = (policy or "off").strip().lower()
    if value not in POLICIES:
        raise ValueError("work_safe must be off, exclude_unsafe, or strict")
    return value


def policy_summary(counts: dict[str, int]) -> dict:
    """Given {'safe','unsafe','unknown'} counts, describe each policy."""
    safe = int(counts.get("safe", 0))
    unsafe = int(counts.get("unsafe", 0))
    unknown = int(counts.get("unknown", 0))
    total = safe + unsafe + unknown
    return {
        "total": total,
        "safe": safe,
        "unsafe": unsafe,
        "unknown": unknown,
        "policies": {
            "off": {
                "included": total,
                "excluded": 0,
                "unknown_included": unknown,
                "label": POLICY_LABELS["off"],
            },
            "exclude_unsafe": {
                "included": safe + unknown,
                "excluded": unsafe,
                "unknown_included": unknown,
                "label": POLICY_LABELS["exclude_unsafe"],
            },
            "strict": {
                "included": safe,
                "excluded": unsafe + unknown,
                "unknown_included": 0,
                "label": POLICY_LABELS["strict"],
            },
        },
    }
