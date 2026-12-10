"""Security advisories from the GitHub Advisory Database (reviewed advisories)."""
import os
from datetime import datetime, timedelta, timezone
from itertools import product

import httpx

from radar.scout.items import RawItem

API = "https://api.github.com/advisories"
TEXT_CHARS = 500


def _utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError(f"naive datetime {dt}; pass a timezone-aware (UTC) datetime")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _headers() -> dict:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token := os.environ.get("GITHUB_TOKEN"):  # optional; raises the rate limit from 60/hour
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _to_item(adv: dict) -> RawItem:
    packages = [{
        "ecosystem": v["package"]["ecosystem"],
        "name": v["package"]["name"],
        "vulnerable_range": v.get("vulnerable_version_range"),
        "fixed_version": v.get("first_patched_version"),  # null when no fix exists yet
    } for v in adv.get("vulnerabilities") or []]
    return RawItem(
        source="ghsa",
        external_id=adv["ghsa_id"],
        url=adv.get("html_url"),
        title=adv.get("summary") or "",
        text=(adv.get("description") or "")[:TEXT_CHARS],
        created_at=datetime.fromisoformat(adv["published_at"]),
        metrics={"cve_id": adv.get("cve_id"), "severity": adv.get("severity"),
                 "packages": packages, "published_at": adv.get("published_at"),
                 "updated_at": adv.get("updated_at")},
        author_hash=None,
    )


def fetch(client: httpx.Client, since: datetime, until: datetime,
          ecosystems: list[str], severities: list[str]) -> list[RawItem]:
    """Advisories updated in [since, until) for each ecosystem and severity, following pagination.

    The API takes one ecosystem and one severity per query, so every pair is queried and
    the results are deduplicated by GHSA ID. Withdrawn advisories are skipped.
    """
    # GitHub's `a..b` range includes both ends, so stop one second before `until`.
    updated = f"{_utc(since)}..{_utc(until - timedelta(seconds=1))}"
    headers = _headers()
    advisories = {}
    for ecosystem, severity in product(ecosystems, severities):
        url, params = API, {"ecosystem": ecosystem, "severity": severity,
                            "updated": updated, "per_page": 100}
        while url:
            response = client.get(url, params=params, headers=headers)
            response.raise_for_status()
            for adv in response.json():
                if not adv.get("withdrawn_at"):  # withdrawing is an update, so it matches
                    advisories[adv["ghsa_id"]] = adv
            url, params = response.links.get("next", {}).get("url"), None  # next URL has the params
    return [_to_item(adv) for adv in advisories.values()]
