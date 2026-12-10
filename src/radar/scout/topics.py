"""Topic-name dedup: normalise names, match them to known topics, and create or merge topics.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.4 (level 2, topic names).
Only spelling-level matches happen here; meaning-level matches are the LLM's job (cluster.py).
"""
import json
import re
from datetime import date
from functools import cache, lru_cache
from pathlib import Path

from rapidfuzz import fuzz

# Repo root is three levels above src/radar/scout/, so this works from any cwd.
ALIASES_FILE = Path(__file__).resolve().parents[3] / "config" / "skill_aliases.json"
# A spelling-level merge needs ratio >= FUZZY_MIN and both names at least FUZZY_MIN_CHARS long;
# short names that differ by a letter or two ("preact"/"react", "nest js"/"next js") are
# different things, so those are left to the LLM.
FUZZY_MIN = 90  # rapidfuzz ratio (0-100), i.e. Levenshtein similarity >= 0.90
FUZZY_MIN_CHARS = 8

# Only dotted "v" versions ("v0.2", "v1.0.3") are dropped. Bare numbers and "V3" stay, so model
# generations ("GPT-4" vs "GPT-5", "DeepSeek V3" vs "V4") remain separate topics.
_VERSION = re.compile(r"\bv\d+(\.\d+)+\b")
_DIGITS = re.compile(r"\d+")
_PUNCT = re.compile(r"[^\w\s+#]|_")


@cache
def load_aliases() -> dict[str, str]:
    """The raw → canonical skill-name map in `config/skill_aliases.json`."""
    return json.loads(ALIASES_FILE.read_text())


@lru_cache(maxsize=65536)
def _normalise(name: str) -> str:
    """Lowercase; drop dotted `v` versions and punctuation other than `+#`; collapse whitespace."""
    lowered = name.lower()
    text = _PUNCT.sub(" ", _VERSION.sub(" ", lowered))
    # A name that is only a version ("2025") would vanish; keep it rather than return "".
    return " ".join(text.split()) or " ".join(lowered.split())


def _normalised_map(aliases: dict[str, str]) -> dict[str, str]:
    return {_normalise(raw): _normalise(target) for raw, target in aliases.items()}


def _canonical(name: str, normalised_map: dict[str, str]) -> str:
    norm = _normalise(name)
    return normalised_map.get(norm, norm)


def canonical(name: str, aliases: dict[str, str]) -> str:
    """The normalised form of `name`, mapped through `aliases` (keys compared normalised)."""
    return _canonical(name, _normalised_map(aliases))


def match_topic(name: str, known: list[dict], aliases: dict) -> int | None:
    """The `topic_id` in `known` that `name` is a spelling of, or None.

    `known` rows have `topic_id`, `canonical_name` and `aliases` (raw names). An exact
    canonical match against a topic's name or any alias wins; otherwise the best
    `fuzz.ratio >= FUZZY_MIN` between names both at least FUZZY_MIN_CHARS long and with the
    same numbers ("claude opus 5" never fuzzy-merges into "claude opus 4") does.
    Different names for the same thing ("TypeSafe Jev") are left to the LLM.
    """
    normalised_map = _normalised_map(aliases)  # built once, not once per alias
    target = _canonical(name, normalised_map)
    best_id, best_ratio = None, 0.0
    for row in known:
        forms = {row["canonical_name"],
                 *(_canonical(a, normalised_map) for a in row["aliases"] or [])}
        if target in forms:
            return row["topic_id"]
        digits = _DIGITS.findall(target)
        long_forms = [f for f in forms
                      if len(f) >= FUZZY_MIN_CHARS and _DIGITS.findall(f) == digits]
        if len(target) < FUZZY_MIN_CHARS or not long_forms:
            continue
        ratio = max(fuzz.ratio(target, form) for form in long_forms)
        if ratio > best_ratio:
            best_id, best_ratio = row["topic_id"], ratio
    return best_id if best_ratio >= FUZZY_MIN else None


def create_or_merge(con, name: str, description: str, kind: str, topic_type: str,
                    first_seen: date, prior_year: int | None) -> int:
    """Return the id of the topic `name` belongs to, creating it if none matches. Does not commit.

    When an existing topic matches, `name` is added to its `aliases` (once) and its other
    fields are left as they are.
    """
    aliases = load_aliases()
    known = con.execute("select topic_id, name, canonical_name, aliases from topics").fetchall()
    topic_id = match_topic(name, known, aliases)
    if topic_id is not None:
        con.execute("""
            update topics set aliases = array_append(aliases, %(name)s)
            where topic_id = %(id)s and name <> %(name)s and not (%(name)s = any(aliases))
        """, {"name": name, "id": topic_id})
        return topic_id
    return con.execute("""
        insert into topics (name, canonical_name, kind, topic_type, description, first_seen,
                            prior_year_mentions)
        values (%s, %s, %s, %s, %s, %s, %s)
        returning topic_id
    """, (name, canonical(name, aliases), kind, topic_type, description, first_seen,
          prior_year)).fetchone()["topic_id"]
