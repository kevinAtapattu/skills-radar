"""Hacker News stories, comment counts and past mentions from the Algolia HN Search API."""
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

import httpx

from radar.scout.items import RawItem, author_hash

API = "https://hn.algolia.com/api/v1"
MAX_HITS = 1000  # Algolia returns at most 1,000 hits per query, however many match
TEXT_CHARS = 500


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError(f"naive datetime {dt}; pass a timezone-aware (UTC) datetime")
    return int(dt.timestamp())


def _window(start: int, end: int) -> str:
    # Sent through httpx params, which URL-encodes ">" and "<"; Algolia rejects them raw.
    return f"created_at_i>={start},created_at_i<{end}"


def _get(client: httpx.Client, endpoint: str, params: dict) -> dict:
    response = client.get(f"{API}/{endpoint}", params=params)
    response.raise_for_status()
    return response.json()


def _search(client: httpx.Client, tags: str, start: int, end: int) -> list[dict]:
    """Every hit tagged `tags` created in [start, end), deduplicated by objectID.

    A window with more than MAX_HITS matches is halved until each half fits.
    """
    data = _get(client, "search_by_date",
                {"tags": tags, "numericFilters": _window(start, end), "hitsPerPage": MAX_HITS})
    if data["nbHits"] > MAX_HITS and end - start > 1:  # a 1-second window can't be split
        mid = (start + end) // 2
        hits = _search(client, tags, start, mid) + _search(client, tags, mid, end)
    else:
        hits = data["hits"]
    return list({h["objectID"]: h for h in hits}.values())


def fetch_stories(client: httpx.Client, start: datetime, end: datetime,
                  min_points: int, min_comments: int) -> list[RawItem]:
    """Stories created in [start, end) with `min_points` points or `min_comments` comments."""
    items = []
    for hit in _search(client, "story", _epoch(start), _epoch(end)):
        points, comments = hit.get("points") or 0, hit.get("num_comments") or 0
        if points < min_points and comments < min_comments:
            continue
        story_id = hit["objectID"]
        items.append(RawItem(
            source="hn",
            external_id=story_id,
            url=hit.get("url") or f"https://news.ycombinator.com/item?id={story_id}",
            title=hit.get("title") or "",
            text=(hit.get("story_text") or "")[:TEXT_CHARS],
            created_at=datetime.fromtimestamp(hit["created_at_i"], timezone.utc),
            metrics={"points": points, "num_comments": comments},
            author_hash=author_hash("hn", hit.get("author")),
        ))
    return items


def fetch_comment_counts(client: httpx.Client, start: datetime,
                         end: datetime) -> list[tuple[str, str, date, int]]:
    """Comments created in [start, end), counted per story and UTC day.

    Returns `("hn", story_id, day, count)` rows. Comment text and authors are not kept.
    """
    counts = Counter(
        (str(hit["story_id"]), datetime.fromtimestamp(hit["created_at_i"], timezone.utc).date())
        for hit in _search(client, "comment", _epoch(start), _epoch(end))
        if hit.get("story_id") is not None
    )
    return [("hn", story_id, day, n) for (story_id, day), n in sorted(counts.items())]


def prior_mentions(client: httpx.Client, terms: list[str], before: date, days: int = 365) -> int:
    """Stories matching each quoted term in [before - days, before) (UTC days), summed over terms."""
    end = datetime.combine(before, time(), timezone.utc)
    start = end - timedelta(days=days)
    return sum(
        _get(client, "search", {"query": f'"{term}"', "tags": "story",
                                "numericFilters": _window(_epoch(start), _epoch(end)),
                                "hitsPerPage": 0})["nbHits"]
        for term in terms
    )
