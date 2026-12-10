"""Hacker News collector against recorded Algolia responses (tests/fixtures/hn/).

Fixtures were fetched on 2026-12-10 (see .superpowers/sdd/2026-12-10-topic-scout/fixtures/README.md).
over_1000.json is the recorded truncated response with nbHits changed from 6455 to 2400.
"""
import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from radar.scout.collect import hn

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "hn"
DEC_10 = datetime(2025, 12, 10, tzinfo=timezone.utc)
DEC_11 = datetime(2025, 12, 11, tzinfo=timezone.utc)


def load(name):
    return json.loads((FIXTURES / name).read_text())


def mock_client(respond):
    """An httpx client whose responses come from `respond(request) -> dict`; records requests."""
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=respond(request))

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def window(request):
    """The (start, end) epoch seconds in a request's numericFilters."""
    lo, hi = request.url.params["numericFilters"].split(",")
    return int(lo.removeprefix("created_at_i>=")), int(hi.removeprefix("created_at_i<"))


@pytest.fixture(autouse=True)
def salt(monkeypatch):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")


def test_fetch_stories_maps_fields_and_filters():
    client, requests = mock_client(lambda r: load("stories_page.json"))

    items = hn.fetch_stories(client, DEC_10, DEC_11, min_points=20, min_comments=10)

    assert [i.external_id for i in items] == ["46225803"]
    item = items[0]
    assert item.source == "hn"
    assert item.title == "Nature's many attempts to evolve a Nostr"
    assert item.url == "https://newsletter.squishy.computer/p/natures-many-attempts-to-evolve-a"
    assert item.metrics == {"points": 204, "num_comments": 170}
    assert item.created_at == datetime(2025, 12, 10, 23, 54, 34, tzinfo=timezone.utc)
    assert item.author_hash is not None and item.author_hash != "fiatjaf"

    (request,) = requests
    assert request.url.path == "/api/v1/search_by_date"
    assert request.url.params["tags"] == "story"
    assert request.url.params["hitsPerPage"] == "1000"
    assert window(request) == (1765324800, 1765411200)
    assert "created_at_i%3E%3D1765324800" in str(request.url)  # Algolia rejects a raw ">"


def test_fetch_stories_low_threshold_keeps_ask_hn_with_item_url_and_short_text():
    client, _ = mock_client(lambda r: load("stories_page.json"))

    items = {i.external_id: i for i in hn.fetch_stories(client, DEC_10, DEC_11, 5, 5)}

    assert "46225738" not in items  # 3 points, 0 comments
    assert "46225827" in items  # 10 points, 2 comments: kept on points
    ask = items["46225583"]  # 2 points, 6 comments: kept on comments
    assert ask.url == "https://news.ycombinator.com/item?id=46225583"
    assert len(ask.text) == 500


def test_fetch_splits_window_when_over_1000_hits():
    over = load("over_1000.json")
    hits = over["hits"]
    start, end = 1764720000, 1765324800
    mid = (start + end) // 2

    def respond(request):
        lo, hi = window(request)
        if (lo, hi) == (start, end):
            return over  # nbHits 2400: more than one query can return
        part = hits[:3] if (lo, hi) == (start, mid) else hits[2:]  # hits[2] in both halves
        return {**over, "nbHits": len(part), "hits": part}

    client, requests = mock_client(respond)
    items = hn.fetch_stories(client, datetime.fromtimestamp(start, timezone.utc),
                             datetime.fromtimestamp(end, timezone.utc), 0, 0)

    assert [window(r) for r in requests] == [(start, end), (start, mid), (mid, end)]
    assert sorted(i.external_id for i in items) == sorted(h["objectID"] for h in hits)


def test_comment_counts_group_by_story_and_utc_day():
    page = load("comments_page.json")
    # Recorded comments are all 2025-12-10 01:5x UTC (still Dec 9 in Toronto). Move one
    # comment on story 46205632 to 2025-12-09 23:59:59 UTC so it falls on the day before.
    moved = next(h for h in page["hits"] if h["objectID"] == "46213141")
    moved["created_at_i"] = 1765324799
    client, requests = mock_client(lambda r: page)

    rows = hn.fetch_comment_counts(client, DEC_10.replace(day=9), DEC_11)

    assert ("hn", "46205632", date(2025, 12, 10), 2) in rows
    assert ("hn", "46205632", date(2025, 12, 9), 1) in rows
    assert ("hn", "46206277", date(2025, 12, 10), 4) in rows
    assert sum(r[3] for r in rows) == 30
    assert len(rows) == len({(r[1], r[2]) for r in rows})
    assert requests[0].url.params["tags"] == "comment"


def test_prior_mentions_sums_terms_and_uses_window():
    def respond(request):
        if request.url.params["query"] == '"langgraph"':
            return load("prior_mentions.json")  # nbHits 99
        return {**load("prior_mentions.json"), "nbHits": 1}

    client, requests = mock_client(respond)

    assert hn.prior_mentions(client, ["langgraph", "lang graph"], before=date(2025, 12, 10)) == 100
    assert [r.url.params["query"] for r in requests] == ['"langgraph"', '"lang graph"']
    for r in requests:
        assert r.url.params["numericFilters"] == "created_at_i>=1733788800,created_at_i<1765324800"
        assert r.url.params["hitsPerPage"] == "0"
