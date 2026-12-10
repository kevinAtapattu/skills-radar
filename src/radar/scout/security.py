"""Security alerts for engineers: which advisories to send today, and their Slack text.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.7. No LLM is involved. Advisories
are `raw_items` with `source='ghsa'` (see collect/advisories.py). Nothing here sends or writes;
the Slack step stores each send with `send_payload(alert)` so the re-send rule can compare.
"""
import re
from datetime import UTC, date, datetime, time, timedelta

from radar.common.config import load_config
from radar.scout.text import plain

RECENT = 3       # security topics with an item in days 0-2 (as_of - 2 .. as_of)
NEWS_LINKS = 3   # item links per "in the news" topic
SEVERITY_RANK = {"low": 0, "moderate": 1, "high": 2, "critical": 3}

# Advisories published or updated on the UTC day `as_of`. Nothing after `as_of` is read.
_ADVISORIES = """
select item_id, external_id as ghsa_id, url, title, metrics, created_at,
       coalesce((metrics->>'updated_at')::timestamptz, created_at) as updated
from raw_items
where source = 'ghsa'
  and ((created_at >= %(start)s and created_at < %(end)s)
       or ((metrics->>'updated_at')::timestamptz >= %(start)s
           and (metrics->>'updated_at')::timestamptz < %(end)s))
"""

# The latest send of each advisory from runs up to `as_of` (this run included, so a re-run
# after sending selects nothing new).
_LAST_SENDS = """
select distinct on (s.advisory_id) s.advisory_id, s.payload
from sends s
join runs r using (run_id)
where s.advisory_id = any(%(ids)s) and r.as_of <= %(as_of)s
order by s.advisory_id, r.as_of desc, s.sent_at desc, s.send_id desc
"""

# Items (created by `as_of`) of security topics that have an item in days 0-2, newest first.
_TOPIC_ITEMS = """
select t.topic_id, t.name, t.description, r.title, r.text, r.url, r.created_at
from topics t
join item_topics it using (topic_id)
join raw_items r using (item_id)
where t.kind = 'security' and r.created_at < %(end)s
  and t.topic_id in (select it2.topic_id
                     from item_topics it2
                     join raw_items r2 using (item_id)
                     where r2.created_at >= %(recent)s and r2.created_at < %(end)s)
order by t.topic_id, r.created_at desc, r.item_id desc
"""


def _cfg(cfg: dict | None) -> dict:
    return cfg if cfg is not None else load_config("sources")["ghsa"]


def _day(as_of: date) -> tuple[datetime, datetime]:
    start = datetime.combine(as_of, time(), UTC)
    return start, start + timedelta(days=1)


def _rank(severity: str | None) -> int:
    return SEVERITY_RANK.get((severity or "").lower(), -1)


def _fix_added(before: list[dict], now: list[dict]) -> bool:
    """True if a package with no fix in some range at the last send now has a new fixed version.

    Packages are matched by (ecosystem, name), not by range: GitHub often narrows the
    vulnerable range when it adds the fix (">= 0" becomes "< 2.0.1").
    """
    unfixed = {(p["ecosystem"], p["name"]) for p in before if not p.get("fixed_version")}
    fixed = {(p["ecosystem"], p["name"], p["fixed_version"])
             for p in before if p.get("fixed_version")}
    return any((p["ecosystem"], p["name"]) in unfixed and p.get("fixed_version")
               and (p["ecosystem"], p["name"], p["fixed_version"]) not in fixed for p in now)


def _reason(adv: dict, last: dict | None, sent: bool) -> str | None:
    """`new`, `severity_rose`, `fix_added`, or None (sent before and nothing to re-send for).

    A send stored without a payload can't be compared, so it is never re-sent.
    """
    if not sent:
        return "new"
    if last is None:
        return None
    if _rank(adv["severity"]) > _rank(last.get("severity")):
        return "severity_rose"
    if _fix_added(last.get("packages") or [], adv["packages"]):
        return "fix_added"
    return None


def _mention_pattern(terms: list[str]) -> re.Pattern:
    """Any of `terms` as a whole word, case-insensitive. A hyphen counts as part of a word,
    so "requests-oauthlib" mentions neither "requests" nor "oauthlib"."""
    alternatives = "|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True))
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])", re.I)


def _security_topics(con, as_of: date) -> dict[int, dict]:
    """Security topics with an item in days 0-2: name, description and items (newest first)."""
    _, end = _day(as_of)
    topics: dict[int, dict] = {}
    for row in con.execute(_TOPIC_ITEMS, {"end": end, "recent": end - timedelta(days=RECENT)}):
        topic = topics.setdefault(row["topic_id"], {
            "name": row["name"], "description": row["description"],
            "newest": row["created_at"], "items": []})
        title = plain(row["title"])
        topic["items"].append({"title": title, "url": row["url"],
                               "haystack": f"{title}\n{plain(row['text'])}"})
    return topics


def _mentioned_by(adv: dict, topics: dict[int, dict]) -> list[int]:
    terms = [adv["ghsa_id"], adv["cve_id"], *(p["name"] for p in adv["packages"])]
    pattern = _mention_pattern([t for t in terms if t])
    return sorted(tid for tid, topic in topics.items()
                  if any(pattern.search(item["haystack"]) for item in topic["items"]))


def select_alerts(con, run_id: int, as_of: date, cfg: dict | None = None) -> list[dict]:
    """Advisories to send for `as_of`, in sending order.

    Candidates are `ghsa` items published or updated on the UTC day `as_of` whose severity
    is in `cfg["severities"]` and that affect a package in `cfg["ecosystems"]` (default:
    config/sources.yaml `ghsa`); only those packages are kept. An advisory never sent
    before is `new`; one sent before is re-sent only if its severity rose or a fixed version
    appeared since its latest send, otherwise it is dropped.

    Advisories mentioned (GHSA ID, CVE ID or package name, whole word) by an item of a
    security topic active in days 0-2 come first, then critical before high, then the most
    recently updated. Each alert has `ghsa_id`, `cve_id`, `severity`, `summary`, `url`,
    `packages`, `published_at`, `updated_at`, `item_id`, `reason` and `topic_ids` (the
    mentioning topics). `run_id` is unused; it keeps the stage signature. Reads only.
    """
    cfg = _cfg(cfg)
    if not cfg.get("enabled", True):
        return []
    ecosystems, severities = set(cfg["ecosystems"]), set(cfg["severities"])
    start, end = _day(as_of)
    candidates = []
    for row in con.execute(_ADVISORIES, {"start": start, "end": end}):
        m = row["metrics"]
        packages = [p for p in m.get("packages") or [] if p["ecosystem"] in ecosystems]
        if (m.get("severity") or "").lower() not in severities or not packages:
            continue
        candidates.append({
            "ghsa_id": row["ghsa_id"], "cve_id": m.get("cve_id"), "severity": m["severity"],
            "summary": row["title"], "url": row["url"], "packages": packages,
            "published_at": row["created_at"], "updated_at": row["updated"],
            "item_id": row["item_id"],
        })
    if not candidates:
        return []

    last = {r["advisory_id"]: r["payload"] for r in con.execute(
        _LAST_SENDS, {"ids": [a["ghsa_id"] for a in candidates], "as_of": as_of})}
    topics = _security_topics(con, as_of)
    alerts = []
    for adv in candidates:
        reason = _reason(adv, last.get(adv["ghsa_id"]), adv["ghsa_id"] in last)
        if reason:
            alerts.append({**adv, "reason": reason, "topic_ids": _mentioned_by(adv, topics)})
    alerts.sort(key=lambda a: (not a["topic_ids"], -_rank(a["severity"]),
                               -a["updated_at"].timestamp(), a["ghsa_id"]))
    return alerts


def security_news(con, run_id: int, as_of: date, cfg: dict | None = None,
                  alerts: list[dict] | None = None) -> list[dict]:
    """Security topics active in days 0-2 that mention none of today's alerts ("in the news").

    `alerts` defaults to `select_alerts(con, run_id, as_of, cfg)`. Each row has `topic_id`,
    `name`, `description` and `links` (up to NEWS_LINKS newest items as `title`, `url`).
    Topics with the newest items come first. Reads only.
    """
    if alerts is None:
        alerts = select_alerts(con, run_id, as_of, cfg)
    matched = {tid for a in alerts for tid in a["topic_ids"]}
    topics = _security_topics(con, as_of)
    news = sorted((tid for tid in topics if tid not in matched),
                  key=lambda tid: (-topics[tid]["newest"].timestamp(), tid))
    return [{"topic_id": tid, "name": topics[tid]["name"],
             "description": topics[tid]["description"],
             "links": [{"title": i["title"], "url": i["url"]}
                       for i in topics[tid]["items"][:NEWS_LINKS]]}
            for tid in news]


def send_payload(alert: dict) -> dict:
    """What the Slack step stores in `sends.payload`: the state the re-send rule compares."""
    return {"severity": alert["severity"], "packages": alert["packages"]}


def _esc(s: str) -> str:
    """Escape the three characters Slack mrkdwn treats as control characters."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _package_line(p: dict) -> str:
    parts = [p["ecosystem"], f"`{_esc(p['name'])}`"]
    if p.get("vulnerable_range"):
        parts.append(_esc(p["vulnerable_range"]))
    parts.append(f"→ fix {_esc(p['fixed_version'])}" if p.get("fixed_version") else "no fix yet")
    return " ".join(parts)


def alert_text(adv: dict) -> str:
    """The Slack mrkdwn alert for one advisory from `select_alerts`.

    One package: `*critical* · pip `requests` <2.32.4 → fix 2.32.4 · CVE-… · <url|GHSA-…>`
    then the summary line. Several packages: the header without a package, then one line per
    package. "no fix yet" replaces "→ fix X" when there is no fixed version; a missing CVE is
    left out. `&`, `<` and `>` in advisory text are escaped as Slack requires.
    """
    ghsa = adv["ghsa_id"]
    url = adv.get("url") or f"https://github.com/advisories/{ghsa}"
    packages = adv.get("packages") or []
    head = [f"*{adv['severity']}*"]
    if len(packages) == 1:
        head.append(_package_line(packages[0]))
    if adv.get("cve_id"):
        head.append(adv["cve_id"])
    head.append(f"<{url}|{ghsa}>")
    lines = [" · ".join(head)]
    if len(packages) > 1:
        lines += [_package_line(p) for p in packages]
    if adv.get("summary"):
        lines.append(_esc(adv["summary"]))
    return "\n".join(lines)
