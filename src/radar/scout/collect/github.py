"""New GitHub repositories and their star counts from the GitHub search API (live runs only).

Stars are today's totals: GitHub has no star history, so backtests never collect this source
(`backtest.REPLAY_SOURCES`).
"""
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from radar.scout.items import RawItem, author_hash

API = "https://api.github.com/search/repositories"
PER_PAGE = 100
MAX_RESULTS = 1000  # the search API returns at most 1,000 results per query, however many match
TEXT_CHARS = 500
MAX_WAIT = 120  # seconds; a later rate-limit reset fails the call instead of stalling it

log = logging.getLogger(__name__)


class RateLimited(Exception):
    """GitHub's rate limit was hit again after one wait for its reset."""


def _utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _headers() -> dict:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token := os.environ.get("GITHUB_TOKEN"):  # optional; search allows 10/min without, 30 with
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _rate_limited(response: httpx.Response) -> bool:
    return (response.status_code in (403, 429)
            and response.headers.get("X-RateLimit-Remaining") == "0"
            and "X-RateLimit-Reset" in response.headers)


class _Searcher:
    """Sends the search requests of one `fetch` call, waiting out the rate limit at most once."""

    def __init__(self, client: httpx.Client, clock: Callable[[], float],
                 sleep: Callable[[float], None]):
        self.client, self.clock, self.sleep = client, clock, sleep
        self.headers = _headers()
        self.waited = False

    def get(self, url: str, params: dict | None) -> httpx.Response:
        response = self.client.get(url, params=params, headers=self.headers)
        if _rate_limited(response):
            if self.waited:
                raise RateLimited(f"GitHub search rate limit hit again after waiting: {url}")
            self.waited = True
            reset = int(response.headers["X-RateLimit-Reset"])
            # The reset is a whole second; one more covers clock skew with GitHub.
            wait = max(reset - self.clock(), 0) + 1
            if wait > MAX_WAIT:
                raise RateLimited(f"GitHub search rate limit resets in {wait:.0f}s,"
                                  f" over {MAX_WAIT}s: {url}")
            self.sleep(wait)
            response = self.client.get(url, params=params, headers=self.headers)
            if _rate_limited(response):
                raise RateLimited(f"GitHub search rate limit hit again after waiting: {url}")
        response.raise_for_status()
        return response

    def search(self, start: int, end: int, min_stars: int) -> list[dict]:
        """Repos created in [start, end) (epoch seconds) with `min_stars` or more.

        A window with more than MAX_RESULTS matches is halved until each half fits.
        """
        # GitHub's `a..b` range includes both ends, so stop one second before `end`.
        params = {"q": f"created:{_utc(start)}..{_utc(end - 1)} stars:>={min_stars}",
                  "sort": "stars", "order": "desc", "per_page": PER_PAGE}
        response = self.get(API, params)
        data = response.json()
        if data["total_count"] > MAX_RESULTS and end - start > 1:  # 1 second can't be split
            mid = (start + end) // 2
            return self.search(start, mid, min_stars) + self.search(mid, end, min_stars)
        if data.get("incomplete_results"):
            log.warning("GitHub search timed out; results may be incomplete: %s", params["q"])
        repos = list(data["items"])
        pages = 1
        while (url := response.links.get("next", {}).get("url")) and \
                pages < MAX_RESULTS // PER_PAGE:
            response = self.get(url, None)  # the next URL carries the params
            repos += response.json()["items"]
            pages += 1
        return repos


def _to_item(repo: dict) -> RawItem:
    description = repo.get("description") or ""
    return RawItem(
        source="github",
        external_id=repo["full_name"],
        url=repo["html_url"],
        title=f"{repo['full_name']}: {description}" if description else repo["full_name"],
        text=description[:TEXT_CHARS],
        created_at=datetime.fromisoformat(repo["created_at"]),
        metrics={"stars": repo["stargazers_count"],
                 "license": (repo.get("license") or {}).get("spdx_id"),
                 "topics": repo.get("topics") or [],
                 "language": repo.get("language")},
        author_hash=author_hash("github", (repo.get("owner") or {}).get("login")),
    )


def fetch(client: httpx.Client, start: datetime, end: datetime, min_stars: int,
          clock: Callable[[], float] = time.time,
          sleep: Callable[[float], None] = time.sleep) -> list[RawItem]:
    """Repos created in [start, end) with at least `min_stars` stars.

    Follows pagination up to the search API's 1,000-result cap and splits windows with more
    matches. On a 403 or 429 with `X-RateLimit-Remaining: 0` it sleeps until
    `X-RateLimit-Reset` (by `clock`, epoch seconds) once per call; a second limit, or a reset
    more than MAX_WAIT seconds away, raises RateLimited. Sends GITHUB_TOKEN as a bearer token only when it is set.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError(f"naive datetime in [{start}, {end}); pass timezone-aware (UTC) datetimes")
    repos = _Searcher(client, clock, sleep).search(int(start.timestamp()), int(end.timestamp()),
                                                   min_stars)
    unique = {r["full_name"]: r for r in repos}  # stars can move a repo across pages
    return [_to_item(r) for r in unique.values()]
