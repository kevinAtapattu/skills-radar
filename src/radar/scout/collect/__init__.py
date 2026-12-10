"""Collectors: fetch items from outside sources into `raw_items`."""
import httpx

USER_AGENT = "skills-radar-scout (IBM Skills Network topic scout)"


def make_client() -> httpx.Client:
    """An HTTP client for the collectors: 30s timeout and a User-Agent naming the project."""
    return httpx.Client(timeout=30, headers={"User-Agent": USER_AGENT})
