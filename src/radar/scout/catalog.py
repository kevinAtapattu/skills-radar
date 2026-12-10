"""Catalog coverage: does our course catalog already cover a topic? (SKILLS-133090)

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.6. Two backends with the same
`.search(term)`: Curator's live catalog API, or a CSV export of the catalog (the default
while there are no Curator credentials). `coverage()` applies the matching rules; the result
feeds `gap` in score.py (none 1.0, partial 0.5, covered 0.1).
"""
import base64
import csv
import os
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from functools import cache
from pathlib import Path

import httpx

from radar.common.config import require_env
from radar.scout.text import plain
from radar.scout.topics import canonical, load_aliases

# 1,369 items were bulk-imported into Curator on this day, so it is not their release date.
BULK_IMPORT = date(2020, 11, 19)
TIMEOUT = 30          # seconds per Curator request
MAX_ITEMS = 10        # matching items returned (and stored in the score breakdown)
DESCRIPTION_CHARS = 200  # description characters kept on returned items
CURATOR_VARS = ("CURATOR_URL", "CURATOR_ACCESS_KEY", "CURATOR_SECRET_KEY")
DEFAULT_CSV = "data/catalog.csv"

_VERSION_DATE = re.compile(r'inserted_at: "([^"]+)"')
_FILE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class CatalogError(RuntimeError):
    """The catalog could not be read (Curator HTTP error, unreadable CSV)."""


@dataclass
class CatalogItem:
    name: str
    skills: list[str]
    description: str
    inserted_at: date | None  # None: unknown (the 2020-11-19 bulk import)
    type: str


def _release_date(value: str | None) -> date | None:
    """The date in an ISO timestamp, or None when missing or on the bulk-import day."""
    if not value:
        return None
    day = date.fromisoformat(value[:10])
    return None if day == BULK_IMPORT else day


# --- matching ----------------------------------------------------------------------------

@cache
def _alias_map() -> dict[str, str]:
    """config/skill_aliases.json with both sides normalised, built once."""
    return {canonical(raw, {}): canonical(target, {}) for raw, target in load_aliases().items()}


def _forms(text: str) -> set[str]:
    """`text` normalised as topics are (topics.canonical), with and without the alias map."""
    norm = canonical(text, {})
    return {norm, _alias_map().get(norm, norm)}


def _phrase(form: str) -> re.Pattern:
    # Normalised text holds only word characters, spaces, "+" and "#", so this is a whole
    # word or phrase: "jev" matches "intro to jev" but not "jevons", "c" not "c++".
    return re.compile(rf"(?<![\w+#]){re.escape(form)}(?![\w+#])")


@dataclass
class _Normalised:
    skills: set[str]
    name: str
    description: str


def _normalised(item: CatalogItem) -> _Normalised:
    return _Normalised(skills={f for s in item.skills for f in _forms(s)},
                       name=canonical(item.name, {}),
                       description=canonical(item.description, {}))


def _match(norm: _Normalised, forms: set[str]) -> str | None:
    """`covered` (a skill, or a word or phrase of the name), `partial` (only the
    description) or None."""
    if forms & norm.skills:
        return "covered"
    patterns = [_phrase(f) for f in forms if f]
    if any(p.search(norm.name) for p in patterns):
        return "covered"
    if any(p.search(norm.description) for p in patterns):
        return "partial"
    return None


def _terms(topic: dict) -> list[str]:
    """The topic's canonical name and aliases, each once (compared normalised)."""
    out, seen = [], set()
    for term in [topic.get("canonical_name") or topic.get("name"), *(topic.get("aliases") or [])]:
        if term and (key := canonical(term, {})) not in seen:
            seen.add(key)
            out.append(term)
    return out


def coverage(topic: dict, as_of: date, catalog) -> tuple[str, list[CatalogItem]]:
    """(`covered` | `partial` | `none`, matching items) for `topic` in `catalog` on `as_of`.

    Searches the topic's canonical name and each alias. `covered`: one of them equals an
    item's skill or is a word or phrase in its name; `partial`: it appears only in
    descriptions. Items first released after `as_of` are ignored, so backtests see the
    catalog as it was. Items with no release date (`inserted_at` None, the 2020-11-19 bulk
    import) are old, so they count on every day. Returns at most MAX_ITEMS items of the
    winning level, newest first, with descriptions cut to DESCRIPTION_CHARS.
    """
    terms = _terms(topic)
    forms = {f for t in terms for f in _forms(t)}
    found: dict[str, list[CatalogItem]] = {"covered": [], "partial": []}
    seen = set()
    for term in terms:
        for item in catalog.search(term):
            key = (item.name, item.type)
            if key in seen or (item.inserted_at is not None and item.inserted_at > as_of):
                continue
            seen.add(key)
            if level := _match(_normalised(item), forms):
                found[level].append(item)
    level = "covered" if found["covered"] else "partial" if found["partial"] else "none"
    items = sorted(found.get(level, []), key=lambda i: (i.inserted_at or date.min, i.name),
                   reverse=True)[:MAX_ITEMS]
    return level, [replace(i, description=i.description[:DESCRIPTION_CHARS]) for i in items]


# --- backends ----------------------------------------------------------------------------

class CuratorCatalog:
    """Curator's catalog API, with the auth and headers of catalog/scripts/fetch-catalog-data.js.

    Each term is fetched once per object (one run). HTTP and transport errors raise
    CatalogError.
    """
    source = "curator"
    snapshot = None  # live: today's catalog, filtered by inserted_at in coverage()

    def __init__(self, url: str, access_key: str, secret_key: str, client: httpx.Client,
                 lti_id: str | None = None, lti_secret: str | None = None):
        self.url = url.rstrip("/")
        self.client = client
        basic = base64.b64encode(f"{access_key}:{secret_key}".encode()).decode()
        self.headers = {"Authorization": f"Basic {basic}", "Content-type": "application/json"}
        if lti_id or lti_secret:
            self.headers["X-SN-LTI"] = f"{lti_id or ''}:{lti_secret or ''}"
        self._cache: dict[str, list[CatalogItem]] = {}

    def search(self, term: str) -> list[CatalogItem]:
        """Published items Curator returns for `q=term` (archived items excluded)."""
        if term not in self._cache:
            try:
                resp = self.client.get(f"{self.url}/api/v3/catalog",
                                       params={"archived": "false", "q": term},
                                       headers=self.headers, timeout=TIMEOUT)
                resp.raise_for_status()
                raw = resp.json()["catalog_items"]
            except (httpx.HTTPError, ValueError, KeyError) as e:
                raise CatalogError(f"Curator catalog search for {term!r} failed: {e}") from e
            self._cache[term] = [_from_curator(r) for r in raw if _published(r)]
        return self._cache[term]


def _published(raw: dict) -> bool:
    # Same filter as fetch-catalog-data.js: published, coming soon, or a published version.
    latest = raw.get("latest_version") or {}
    return not raw.get("archived") and bool(
        raw.get("published") or raw.get("coming_soon") or latest.get("published"))


def _from_curator(raw: dict) -> CatalogItem:
    return CatalogItem(
        name=raw.get("name") or "",
        skills=[s for s in raw.get("skills") or [] if isinstance(s, str)],
        description=plain(f"{raw.get('short_description') or ''} "
                          f"{raw.get('long_description') or ''}"),
        inserted_at=_release_date(raw.get("inserted_at")),
        type=raw.get("type") or "")


class CsvCatalog:
    """A CSV export of the catalog (the format of catalog_skills_network_<date>.csv).

    Read once, on the first search. `inserted_at` is the earliest version's date.
    """
    source = "csv"

    def __init__(self, path: Path):
        self.path = Path(path)
        found = _FILE_DATE.search(self.path.name)
        if found:
            self.snapshot = found.group()
        else:
            mtime = self.path.stat().st_mtime if self.path.exists() else 0
            self.snapshot = datetime.fromtimestamp(mtime, UTC).date().isoformat()
        self._items: list[tuple[CatalogItem, _Normalised]] | None = None

    def _load(self) -> list[tuple[CatalogItem, _Normalised]]:
        if self._items is None:
            try:
                with self.path.open(newline="", encoding="utf-8-sig") as f:
                    rows = list(csv.DictReader(f))
            except (OSError, csv.Error, UnicodeDecodeError) as e:
                raise CatalogError(f"cannot read catalog CSV {self.path}: {e}") from e
            items = [_from_csv(r) for r in rows if (r.get("Archived") or "").lower() != "true"]
            self._items = [(i, _normalised(i)) for i in items]
        return self._items

    def search(self, term: str) -> list[CatalogItem]:
        """Items with `term` as a skill or as a word or phrase in the name or description."""
        forms = _forms(term)
        return [item for item, norm in self._load() if _match(norm, forms)]


def _from_csv(row: dict) -> CatalogItem:
    versions = _VERSION_DATE.findall(row.get("Versions") or "")
    first = min(versions) if versions else row.get("Inserted at") or row.get("Created at")
    return CatalogItem(
        name=row.get("Name") or "",
        skills=[s.strip() for s in (row.get("Skills") or "").split(",") if s.strip()],
        description=plain(f"{row.get('Short description') or ''} "
                          f"{row.get('Long description') or ''}"),
        inserted_at=_release_date(first),
        type=row.get("Type") or "")


def catalog_from_env(client: httpx.Client | None = None) -> CuratorCatalog | CsvCatalog | None:
    """Curator when CURATOR_URL, CURATOR_ACCESS_KEY and CURATOR_SECRET_KEY are all set,
    else the CSV at CATALOG_CSV (default data/catalog.csv), else None (coverage not checked).

    LTI_ID / LTI_SECRET, when set, add Curator's X-SN-LTI header. A Curator catalog uses
    `client`, or a new client that stays open for the process when it is None.
    """
    if all(os.environ.get(n) for n in CURATOR_VARS):
        env = require_env(*CURATOR_VARS)
        return CuratorCatalog(env["CURATOR_URL"], env["CURATOR_ACCESS_KEY"],
                              env["CURATOR_SECRET_KEY"], client or httpx.Client(),
                              lti_id=os.environ.get("LTI_ID"),
                              lti_secret=os.environ.get("LTI_SECRET"))
    path = Path(os.environ.get("CATALOG_CSV") or DEFAULT_CSV)
    return CsvCatalog(path) if path.is_file() else None
