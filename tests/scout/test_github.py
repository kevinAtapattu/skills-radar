"""GitHub repo collector against a recorded search response (tests/fixtures/github/).

search_page.json was fetched keyless on 2026-12-11 from
https://api.github.com/search/repositories?q=created:2025-12-09T00:00:00Z..2025-12-09T23:59:59Z+stars:>=50&sort=stars&order=desc&per_page=5
and trimmed to the fields below (owner and license cut down too). The real response had a
Link rel="next" header and X-RateLimit-Limit 10 (keyless search). total_count is the real 183.
"""
import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from radar.scout import backtest
from radar.scout.collect import collect, enabled_sources, github
from radar.scout.items import author_hash
from radar.scout.runs import start_run

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "github"
DEC_9 = datetime(2025, 12, 9, tzinfo=UTC)
DEC_10 = datetime(2025, 12, 10, tzinfo=UTC)


def load(name="search_page.json"):
    return json.loads((FIXTURES / name).read_text())


def mock_client(respond):
    """An httpx client whose responses come from `respond(request) -> httpx.Response`."""
    requests = []

    def handler(request):
        requests.append(request)
        return respond(request)

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def window(request):
    """The (start, end) of a request's `created:a..b` qualifier, as datetimes."""
    created = next(p for p in request.url.params["q"].split() if p.startswith("created:"))
    lo, hi = created.removeprefix("created:").split("..")
    return datetime.fromisoformat(lo), datetime.fromisoformat(hi)


class FakeTime:
    """An injectable clock and sleep: sleeping moves the clock forward."""

    def __init__(self, now=1_000.0):
        self.now = now
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def limited(status=403, reset=1_060):
    return httpx.Response(status, json={"message": "API rate limit exceeded"},
                          headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def test_github_fields_and_licence():
    page = load()
    page["items"][4]["description"] = None  # a repo without a description
    client, requests = mock_client(lambda r: httpx.Response(200, json=page))

    items = {i.external_id: i for i in github.fetch(client, DEC_9, DEC_10, min_stars=50)}

    assert sorted(items) == sorted(r["full_name"] for r in load()["items"])
    item = items["NoeFabris/opencode-antigravity-auth"]
    assert item.source == "github"
    assert item.url == "https://github.com/NoeFabris/opencode-antigravity-auth"
    description = load()["items"][0]["description"]
    assert item.title == f"NoeFabris/opencode-antigravity-auth: {description}"
    assert item.text == description
    assert item.created_at == datetime(2025, 12, 9, 23, 46, 18, tzinfo=UTC)
    assert item.metrics == {"stars": 11162, "license": "MIT",
                            "topics": ["claude", "gemini", "google", "opencode"],
                            "language": "TypeScript"}
    assert item.author_hash == author_hash("github", "NoeFabris") != "NoeFabris"
    # The licence is the SPDX id, or null when GitHub found none.
    assert items["cporter202/API-mega-list"].metrics["license"] is None
    assert items["SynkraAI/aiox-core"].metrics["license"] == "NOASSERTION"
    assert items["farouqaldori/vibe-notch"].metrics["license"] == "Apache-2.0"
    bare = items["farouqaldori/vibe-notch"]
    assert (bare.title, bare.text, bare.metrics["topics"]) == ("farouqaldori/vibe-notch", "", [])

    (request,) = requests
    assert (request.url.host, request.url.path) == ("api.github.com", "/search/repositories")
    assert request.url.params["q"] == \
        "created:2025-12-09T00:00:00Z..2025-12-09T23:59:59Z stars:>=50"
    assert request.url.params["sort"] == "stars"
    assert request.url.params["order"] == "desc"
    assert request.url.params["per_page"] == "100"
    assert request.headers["Accept"] == "application/vnd.github+json"
    assert "Authorization" not in request.headers


def test_token_is_sent_only_when_set(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    client, requests = mock_client(lambda r: httpx.Response(200, json=load()))
    github.fetch(client, DEC_9, DEC_10, min_stars=50)
    assert requests[0].headers["Authorization"] == "Bearer t0ken"

    monkeypatch.setenv("GITHUB_TOKEN", "")
    client, requests = mock_client(lambda r: httpx.Response(200, json=load()))
    github.fetch(client, DEC_9, DEC_10, min_stars=50)
    assert "Authorization" not in requests[0].headers


def test_follows_pagination():
    page = load()
    first, second = dict(page, items=page["items"][:3]), dict(page, items=page["items"][3:])
    next_url = ("https://api.github.com/search/repositories?q=created%3A2025-12-09T00%3A00%3A00Z"
                "..2025-12-09T23%3A59%3A59Z+stars%3A%3E%3D50&sort=stars&order=desc"
                "&per_page=100&page=2")

    def respond(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=second)
        return httpx.Response(200, json=first, headers={"Link": f'<{next_url}>; rel="next"'})

    client, requests = mock_client(respond)
    items = github.fetch(client, DEC_9, DEC_10, min_stars=50)

    assert sorted(i.external_id for i in items) == sorted(r["full_name"] for r in page["items"])
    assert [str(r.url) for r in requests][1] == next_url


def test_pagination_stops_at_the_1000_result_cap():
    page = load()
    page["total_count"] = 1000  # fits one window, so no split

    def respond(request):
        n = int(request.url.params.get("page", 1))
        body = dict(page, items=[dict(r, full_name=f"{r['full_name']}-{n}")
                                 for r in page["items"]])
        nxt = str(request.url.copy_merge_params({"page": n + 1}))
        return httpx.Response(200, json=body, headers={"Link": f'<{nxt}>; rel="next"'})

    client, requests = mock_client(respond)
    items = github.fetch(client, DEC_9, DEC_10, min_stars=50)

    assert len(requests) == 10  # 10 pages of 100 = the search API's 1,000 results
    assert len(items) == 10 * len(page["items"])


def test_splits_window_when_over_1000_results():
    page = load()
    full = page["items"]

    def respond(request):
        lo, hi = window(request)
        if (lo, hi) == (DEC_9, datetime(2025, 12, 9, 23, 59, 59, tzinfo=UTC)):
            return httpx.Response(200, json=dict(page, total_count=2400, items=full))
        half = [r for r in full if lo <= datetime.fromisoformat(r["created_at"]) <= hi]
        return httpx.Response(200, json=dict(page, total_count=len(half), items=half))

    client, requests = mock_client(respond)
    items = github.fetch(client, DEC_9, DEC_10, min_stars=50)

    mid = datetime(2025, 12, 9, 12, tzinfo=UTC)
    assert [window(r) for r in requests] == [
        (DEC_9, datetime(2025, 12, 9, 23, 59, 59, tzinfo=UTC)),
        (DEC_9, datetime(2025, 12, 9, 11, 59, 59, tzinfo=UTC)),  # halves never overlap
        (mid, datetime(2025, 12, 9, 23, 59, 59, tzinfo=UTC)),
    ]
    assert sorted(i.external_id for i in items) == sorted(r["full_name"] for r in full)


@pytest.mark.parametrize("status", [403, 429])
def test_rate_limit_sleeps_until_reset(status):
    fake = FakeTime(now=1_000.0)
    responses = iter([limited(status, reset=1_060), httpx.Response(200, json=load())])
    client, requests = mock_client(lambda r: next(responses))

    items = github.fetch(client, DEC_9, DEC_10, min_stars=50,
                         clock=fake.clock, sleep=fake.sleep)

    assert fake.sleeps == [61]  # until the reset second, plus one for clock skew
    assert len(requests) == 2 and str(requests[0].url) == str(requests[1].url)
    assert len(items) == len(load()["items"])


def test_rate_limit_sleeps_at_most_once_per_call_then_raises():
    fake = FakeTime(now=1_000.0)
    page = load()
    next_url = "https://api.github.com/search/repositories?q=x&page=2"
    responses = iter([limited(reset=1_010),
                      httpx.Response(200, json=page, headers={"Link": f'<{next_url}>; rel="next"'}),
                      limited(reset=1_100)])
    client, requests = mock_client(lambda r: next(responses))

    with pytest.raises(github.RateLimited, match="rate limit"):
        github.fetch(client, DEC_9, DEC_10, min_stars=50, clock=fake.clock, sleep=fake.sleep)
    assert fake.sleeps == [11]
    assert len(requests) == 3


def test_rate_limit_reset_beyond_the_cap_raises_without_sleeping():
    fake = FakeTime(now=1_000.0)
    client, requests = mock_client(lambda r: limited(reset=1_000 + github.MAX_WAIT))
    with pytest.raises(github.RateLimited, match="resets in"):
        github.fetch(client, DEC_9, DEC_10, min_stars=50, clock=fake.clock, sleep=fake.sleep)
    assert fake.sleeps == [] and len(requests) == 1

    # Just inside the cap (reset + 1s margin = 120s) still waits.
    fake = FakeTime(now=1_000.0)
    responses = iter([limited(reset=1_000 + github.MAX_WAIT - 1), httpx.Response(200, json=load())])
    client, _ = mock_client(lambda r: next(responses))
    github.fetch(client, DEC_9, DEC_10, min_stars=50, clock=fake.clock, sleep=fake.sleep)
    assert fake.sleeps == [github.MAX_WAIT] == [120]


def test_other_403_raises_without_sleeping():
    fake = FakeTime()
    client, _ = mock_client(lambda r: httpx.Response(
        403, json={"message": "Forbidden"}, headers={"X-RateLimit-Remaining": "7"}))
    with pytest.raises(httpx.HTTPStatusError):
        github.fetch(client, DEC_9, DEC_10, min_stars=50, clock=fake.clock, sleep=fake.sleep)
    assert fake.sleeps == []


def test_naive_datetimes_are_refused():
    client, _ = mock_client(lambda r: httpx.Response(200, json=load()))
    with pytest.raises(ValueError, match="naive"):
        github.fetch(client, datetime(2025, 12, 9), DEC_10, min_stars=50)


def test_collect_github_uses_config_min_stars_and_the_live_window(db, monkeypatch):
    monkeypatch.chdir(REPO)  # collect reads config/sources.yaml
    assert "github" in enabled_sources()
    client, requests = mock_client(lambda r: httpx.Response(200, json=load()))
    as_of = date(2025, 12, 10)
    run_id = start_run(db, as_of, "live")

    assert collect(db, run_id, "github", as_of, client, days=2) == len(load()["items"])

    (request,) = requests
    assert request.url.params["q"] == \
        "created:2025-12-09T00:00:00Z..2025-12-10T23:59:59Z stars:>=50"
    stored = db.execute("select source, metrics from raw_items"
                        " where external_id = 'NoeFabris/opencode-antigravity-auth'").fetchone()
    assert stored["source"] == "github" and stored["metrics"]["stars"] == 11162


def test_replays_stay_hacker_news_only():
    # GitHub has no star history, so replays never collect it (live runs only).
    assert backtest.REPLAY_SOURCES == ("hn",)
