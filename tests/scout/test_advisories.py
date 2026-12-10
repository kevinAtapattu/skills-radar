"""GitHub Advisory collector and `collect()` against recorded responses (tests/fixtures/).

Fixtures were fetched on 2026-12-10 (see .superpowers/sdd/2026-12-10-topic-scout/fixtures/README.md).
ghsa/no_fix.json is one advisory object taken from a recorded page.
ghsa/withdrawn.json is page1.json with GHSA-3pfc-79r8-p8r7's withdrawn_at set by hand.
"""
import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from radar.scout.collect import advisories, collect
from radar.scout.runs import start_run

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures"
# The Link header recorded with ghsa/page1.json.
PAGE2_URL = ("https://api.github.com/advisories?ecosystem=pip&severity=high&per_page=3"
             "&after=Y3Vyc29yOnYyOpK0MjAyNi0xMi0wOVQxOToyNTo0OVrOAAhu1Q%3D%3D")
SINCE = datetime(2026, 12, 9, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 10, tzinfo=timezone.utc)


def load(name):
    return json.loads((FIXTURES / name).read_text())


def mock_client(respond):
    """An httpx client whose responses come from `respond(request) -> Response`; records requests."""
    requests = []

    def handler(request):
        requests.append(request)
        return respond(request)

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def two_pages(request):
    if "after" in request.url.params:
        return httpx.Response(200, json=load("ghsa/page2.json"))
    return httpx.Response(200, json=load("ghsa/page1.json"),
                          headers={"Link": f'<{PAGE2_URL}>; rel="next"'})


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def test_advisory_fields_and_pagination():
    client, requests = mock_client(two_pages)

    items = advisories.fetch(client, SINCE, UNTIL, ["pip"], ["high"])

    assert len(requests) == 2
    first = requests[0].url
    assert (first.host, first.path) == ("api.github.com", "/advisories")
    assert first.params["ecosystem"] == "pip"
    assert first.params["severity"] == "high"
    assert first.params["per_page"] == "100"
    assert first.params["updated"] == "2026-12-09T00:00:00+00:00..2026-12-09T23:59:59+00:00"
    assert str(requests[1].url) == PAGE2_URL
    assert "authorization" not in requests[0].headers

    assert len(items) == 6
    cms = next(i for i in items if i.external_id == "GHSA-vwcw-r26r-22cc")
    assert cms.source == "ghsa"
    assert cms.url == "https://github.com/advisories/GHSA-vwcw-r26r-22cc"
    assert cms.created_at == datetime(2026, 12, 9, 0, 46, 30, tzinfo=timezone.utc)
    assert cms.author_hash is None
    assert cms.metrics == {
        "cve_id": None,
        "severity": "high",
        "packages": [
            {"ecosystem": "pip", "name": "django-cms", "vulnerable_range": ">= 3.0, < 5.0.10",
             "fixed_version": "5.0.10"},
            {"ecosystem": "pip", "name": "django-cms", "vulnerable_range": ">= 5.1.0, < 5.1.1",
             "fixed_version": "5.1.1"},
        ],
        "published_at": "2026-12-09T00:46:30Z",
        "updated_at": "2026-12-09T00:46:33Z",
    }
    ray = next(i for i in items if i.external_id == "GHSA-3pfc-79r8-p8r7")
    assert ray.metrics["cve_id"] == "CVE-2026-126195"


def test_advisory_without_fix_is_kept_and_combinations_dedup(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    client, requests = mock_client(lambda r: httpx.Response(200, json=[load("ghsa/no_fix.json")]))

    items = advisories.fetch(client, SINCE, UNTIL, ["pip", "npm"], ["high", "critical"])

    combos = {(r.url.params["ecosystem"], r.url.params["severity"]) for r in requests}
    assert combos == {("pip", "high"), ("pip", "critical"), ("npm", "high"), ("npm", "critical")}
    assert all(r.headers["authorization"] == "Bearer t0ken" for r in requests)
    (item,) = items  # the same advisory came back four times
    assert item.external_id == "GHSA-m6xr-c2x3-g93f"
    assert [p["fixed_version"] for p in item.metrics["packages"]] == [None, None]


def test_withdrawn_advisory_is_skipped():
    client, _ = mock_client(lambda r: httpx.Response(200, json=load("ghsa/withdrawn.json")))

    items = advisories.fetch(client, SINCE, UNTIL, ["pip"], ["high"])

    assert sorted(i.external_id for i in items) == ["GHSA-8hwc-9vw4-p6q9", "GHSA-ccv3-xq4j-5gw7"]


def test_collect_window_never_passes_as_of(db, monkeypatch):
    monkeypatch.chdir(REPO)  # collect reads config/sources.yaml
    as_of, days = date(2025, 12, 10), 2
    window_start = int(datetime(2025, 12, 9, tzinfo=timezone.utc).timestamp())
    end_of_as_of = int(datetime(2025, 12, 11, tzinfo=timezone.utc).timestamp())

    comments = load("hn/comments_page.json")
    comments["hits"][0]["story_id"] = 46225803  # one comment on a stored story; the rest are orphans

    def respond(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=load("ghsa/page1.json"))
        page = "hn/stories_page.json" if request.url.params["tags"] == "story" else None
        return httpx.Response(200, json=load(page) if page else comments)

    client, requests = mock_client(respond)
    run_id = start_run(db, as_of, "live")

    assert collect(db, run_id, "hn", as_of, client, days=days) == 12  # every story, no filter
    assert collect(db, run_id, "ghsa", as_of, client, days=days) == 3

    for r in requests:
        if r.url.host == "api.github.com":
            lo, hi = r.url.params["updated"].split("..")
            assert lo == "2025-12-09T00:00:00+00:00"
            assert hi == "2025-12-10T23:59:59+00:00"  # inclusive bound, still inside as_of
        else:
            lo, hi = r.url.params["numericFilters"].split(",")
            assert lo == f"created_at_i>={window_start}"
            assert hi == f"created_at_i<{end_of_as_of}"  # exclusive bound at as_of + 1 day
    activity = db.execute("""
        select r.external_id, a.day, a.comments
        from item_activity a join raw_items r using (item_id)""").fetchall()
    assert activity == [{"external_id": "46225803", "day": date(2025, 12, 10), "comments": 1}]
    assert db.execute("select count(*) as n from raw_items").fetchone()["n"] == 15
