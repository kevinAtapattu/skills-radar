"""Collected items (`raw_items`) and their daily comment activity (`item_activity`)."""
import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlsplit, urlunsplit

from psycopg.types.json import Jsonb

from radar.common.config import require_env


@dataclass
class RawItem:
    source: str
    external_id: str
    url: str | None
    title: str
    text: str
    created_at: datetime  # timezone-aware (UTC)
    metrics: dict
    author_hash: str | None


def normalize_url(url: str | None) -> str | None:
    """Return `url` with a lowercase host and no `www.`, fragment, `utm_*` params or trailing `/`."""
    if not url:
        return None
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    query = "&".join(p for p in parts.query.split("&")
                     if p and not p.lower().startswith("utm_"))
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), query, ""))


def author_hash(source: str, author: str | None) -> str | None:
    """Return a salted 16-hex-char hash of `author`, or None. Exits if AUTHOR_SALT is unset.

    The salt keeps the hash from being reversed by hashing a list of known usernames.
    """
    if author is None:
        return None
    salt = require_env("AUTHOR_SALT")["AUTHOR_SALT"]
    return hashlib.sha256(f"{source}:{author}:{salt}".encode()).hexdigest()[:16]


# The `where not exists` skips an item whose normalized URL is already stored under
# another (source, external_id). `xmax = 0` is true only for a freshly inserted row.
_INSERT_ITEM = """
insert into raw_items (source, external_id, url, url_norm, title, text, created_at,
                       metrics, author_hash, run_id)
select %(source)s, %(external_id)s, %(url)s, %(url_norm)s, %(title)s, %(text)s,
       %(created_at)s, %(metrics)s, %(author_hash)s, %(run_id)s
where not exists (select 1 from raw_items
                  where url_norm = %(url_norm)s
                    and (source, external_id) <> (%(source)s, %(external_id)s))
on conflict (source, external_id) do update set metrics = excluded.metrics
returning (xmax = 0) as inserted
"""


def save_items(con, run_id: int, items: list[RawItem]) -> int:
    """Store `items` and return how many are new. Does not commit.

    An item already stored under the same (source, external_id) only has its metrics
    updated. An item whose normalized URL is stored under another id is skipped.
    """
    new = 0
    for item in items:
        row = con.execute(_INSERT_ITEM, {
            "source": item.source, "external_id": item.external_id, "url": item.url,
            "url_norm": normalize_url(item.url), "title": item.title, "text": item.text,
            "created_at": item.created_at, "metrics": Jsonb(item.metrics),
            "author_hash": item.author_hash, "run_id": run_id,
        }).fetchone()
        new += bool(row and row["inserted"])
    return new


def save_activity(con, rows: list[tuple[str, str, date, int]]) -> None:
    """Upsert `(source, external_id, day, comments)` rows into `item_activity`. Does not commit.

    Rows whose item isn't stored (e.g. comments on stories below the HN filter) are
    skipped; no placeholder item is created.
    """
    for source, external_id, day, comments in rows:
        con.execute("""
            insert into item_activity (item_id, day, comments)
            select item_id, %s, %s from raw_items where source = %s and external_id = %s
            on conflict (item_id, day) do update set comments = excluded.comments
        """, (day, comments, source, external_id))
