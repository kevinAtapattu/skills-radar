"""Collectors: fetch items from outside sources into `raw_items`."""
from datetime import UTC, date, datetime, time, timedelta

import httpx

from radar.common.config import load_config
from radar.scout.collect import advisories, github, hn
from radar.scout.items import save_activity, save_items

SOURCES = ("hn", "ghsa", "github")
# Sources whose counts are today's totals (GitHub stars have no history): collected by
# default only in live runs, never in backfills or backtests.
LIVE_ONLY_SOURCES = frozenset({"github"})
USER_AGENT = "skills-radar-scout (IBM Skills Network topic scout)"


def make_client() -> httpx.Client:
    """An HTTP client for the collectors: 30s timeout and a User-Agent naming the project."""
    return httpx.Client(timeout=30, headers={"User-Agent": USER_AGENT})


def enabled_sources(config: dict | None = None) -> list[str]:
    """The SOURCES marked `enabled` in `config` (default: config/sources.yaml)."""
    config = load_config("sources") if config is None else config
    return [s for s in SOURCES if config.get(s, {}).get("enabled")]


def collect(con, run_id: int, source: str, as_of: date,
            client: httpx.Client | None = None, days: int = 1) -> int:
    """Fetch `source` for the UTC days [as_of - days + 1, as_of], store it and commit.

    Nothing created at or after `as_of + 1 day 00:00 UTC` is requested.
    Returns the number of new items.
    """
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    config = load_config("sources")
    if source not in enabled_sources(config):
        raise ValueError(f"source {source!r} is not one of the enabled sources in config/sources.yaml")
    settings = config[source]
    start = datetime.combine(as_of - timedelta(days=days - 1), time(), UTC)
    end = datetime.combine(as_of + timedelta(days=1), time(), UTC)  # exclusive

    own_client = client is None
    client = client or make_client()
    try:
        if source == "hn":
            items = hn.fetch_stories(client, start, end)
            activity = hn.fetch_comment_counts(client, start, end)
        elif source == "github":
            items = github.fetch(client, start, end, settings["min_stars"])
            activity = []
        else:
            items = advisories.fetch(client, start, end,
                                     settings["ecosystems"], settings["severities"])
            activity = []
    finally:
        if own_client:
            client.close()

    new = save_items(con, run_id, items)
    save_activity(con, activity)  # after the items, so activity on new stories is kept
    con.commit()
    return new
