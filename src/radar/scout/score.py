"""Plain, inspectable scoring of course topics: priority = N x U x R x T.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.5. Every weight and cap comes from
config/scoring.yaml; every input and part is stored in `topic_scores.breakdown`. No LLM output
is a number here; the LLM only supplied the topic's `kind` and `topic_type`.
"""
import json
import math
import re
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from radar.common.config import load_config
from radar.scout.text import plain

WINDOW = 31      # days of signals read: days 0-2 for r, days 3-30 for the baseline
BASELINE = 28    # days 3-30
RECENT = 3       # days 0-2
WEEK = 7

# Brief: pip install|npm i|npx |brew install|docker run|uv add. "npm i" is limited to the
# word "i" or "install", so "npm is slow" is not a hint.
_INSTALL = re.compile(r"pip install|npm i(?:nstall)?\b|npx |brew install|docker run|uv add")
_LEARN = re.compile(r"(?i)how to|tutorial|getting started|show hn|example|guide")


def _cfg(cfg: dict | None) -> dict:
    return cfg if cfg is not None else load_config("scoring")


def urgency(r: int, lam: float, daily: list[int], n_sources: int, cfg: dict | None = None) -> dict:
    """Growth g, persistence p, breadth b, significance z and urgency u (spec §6.5).

    `r` = mentions in days 0-2, `lam` = daily baseline over days 3-30, `daily` = the last 7
    days' mentions (oldest first), `n_sources` = sources with mentions in days 0-2.
    """
    c = _cfg(cfg)["urgency"]
    g = min(max(math.log2((r / RECENT + 0.5) / (lam + 0.5)) / c["ratio_cap_log2"], 0.0), 1.0)
    p = sum(1 for d in daily if d > lam + 1) / WEEK
    b = min(max(n_sources - 1, 0), 2) / 2
    z = (r - RECENT * lam) / math.sqrt(RECENT * lam + 1)
    u = c["w_g"] * g + c["w_p"] * p + c["w_b"] * b
    return {"g": g, "p": p, "b": b, "z": z, "u": u}


def newness(prior_year: int | None, cfg: dict | None = None) -> float:
    """exp(-prior_year / scale); 1.0 when the prior count is unknown (caller adds the label)."""
    if prior_year is None:
        return 1.0
    return math.exp(-prior_year / _cfg(cfg)["newness"]["scale"])


def relevance(teachable: float, learn_intent: float, gap: float, demand: float,
              cfg: dict | None = None) -> float:
    c = _cfg(cfg)["relevance"]
    return (c["w_teachable"] * teachable + c["w_learn"] * learn_intent
            + c["w_gap"] * gap + c["w_demand"] * demand)


def _host_path(url: str | None) -> tuple[str, str]:
    if not url:
        return "", ""
    parts = urlsplit(url.strip())
    return parts.netloc.lower().removeprefix("www."), parts.path.lower()


def _checks(items: list[dict], licences: list[str]) -> dict[str, bool]:
    """Which teachable checks any item meets: a GitHub repo URL, a docs URL, and a third.

    The third is `licence` (a GitHub repo item whose `metrics.license` is in `licences`) when
    any item comes from GitHub, else `install` (an install hint in a title or text).
    """
    repo = docs = install = licence = False
    has_github = False
    for item in items:
        host, path = _host_path(item.get("url"))
        repo |= host == "github.com" and len([s for s in path.split("/") if s]) >= 2
        docs |= host.startswith("docs.") or "readthedocs" in host or "/docs" in path
        text = f"{plain(item.get('title'))} {plain(item.get('text'))}"
        install |= bool(_INSTALL.search(text))
        if item.get("source") == "github":
            has_github = True
            licence |= (item.get("metrics") or {}).get("license") in licences
    if has_github:
        return {"repo": repo, "docs": docs, "licence": licence}
    return {"repo": repo, "docs": docs, "install": install}


def teachable(items: list[dict], cfg: dict | None = None) -> float:
    """Share of the 3 checks met by any item (`source`, `url`, `title`, `text`, `metrics`;
    text may be HTML). See `_checks`; the licence allow-list is `osi_licences` in `cfg`."""
    return sum(_checks(items, _cfg(cfg)["osi_licences"]).values()) / 3


def learn_intent(titles: list[str]) -> float:
    """min(3 x share of titles that read as tutorials, 1)."""
    if not titles:
        return 0.0
    share = sum(1 for t in titles if _LEARN.search(t or "")) / len(titles)
    return min(3 * share, 1.0)


def stage(n_sources: int, has_docs: bool, authors: int, p_days: int, covered: bool,
          rate7: float, peak28: float) -> str:
    """The topic's stage label.

    Checked in this order: `saturated` (the 7-day rate is below its 28-day peak; a topic
    whose activity all falls in the last 7 days never is), `too early` (one source, no docs
    and fewer than 3 authors), `sweet spot` (2+ sources, docs, elevated on 4+ of the last 7
    days, not covered), otherwise `emerging`.
    """
    if rate7 < peak28:
        return "saturated"
    if n_sources <= 1 and not has_docs and authors < 3:
        return "too early"
    if n_sources >= 2 and has_docs and p_days >= 4 and not covered:
        return "sweet spot"
    return "emerging"


# Course topics with enough evidence in days 0-2: items, and distinct non-null author hashes.
_EVIDENCE = """
select t.topic_id, t.name, t.canonical_name, t.aliases, t.kind, t.topic_type, t.description,
       t.first_seen, t.prior_year_mentions,
       count(*) as n_items, count(distinct r.author_hash) as n_authors
from topics t
join item_topics it using (topic_id)
join raw_items r using (item_id)
where t.kind = 'course' and r.created_at >= %(recent)s and r.created_at < %(end)s
group by t.topic_id
having count(*) >= %(min_items)s and count(distinct r.author_hash) >= %(min_authors)s
order by t.topic_id
"""

_SIGNALS = """
select topic_id, day, source, mentions from topic_signals
where topic_id = any(%(ids)s) and day between %(start)s and %(as_of)s
"""

_ITEMS = """
select it.topic_id, r.source, r.url, r.title, r.text, r.metrics from item_topics it
join raw_items r using (item_id)
where it.topic_id = any(%(ids)s) and r.created_at < %(end)s
"""

_INSERT = """
insert into topic_scores (run_id, topic_id, as_of, priority, n, u, r, t, coverage, stage,
                          labels, breakdown)
values (%(run_id)s, %(topic_id)s, %(as_of)s, %(priority)s, %(n)s, %(u)s, %(r)s, %(t)s,
        %(coverage)s, %(stage)s, %(labels)s, %(breakdown)s)
"""


def _jsonable(x):
    return asdict(x) if is_dataclass(x) and not isinstance(x, type) else x


def _series(signals: list[dict], as_of: date) -> tuple[list[int], set[str]]:
    """Daily mentions over the window summed over sources (oldest first), and the sources
    with mentions in days 0-2."""
    by_day = {as_of - timedelta(days=d): 0 for d in range(WINDOW)}
    sources = set()
    for s in signals:
        by_day[s["day"]] += s["mentions"]
        if s["day"] > as_of - timedelta(days=RECENT) and s["mentions"] > 0:
            sources.add(s["source"])
    return [by_day[d] for d in sorted(by_day)], sources


def score_topics(con, run_id: int, as_of: date,
                 coverage_fn: Callable[[dict, date], tuple[str, list]] = lambda t, d: ("none", []),
                 cfg: dict | None = None, catalog_source: str | None = None,
                 catalog_snapshot: str | None = None) -> int:
    """Write this run's `topic_scores` from `topic_signals` and return the number of rows.

    Scores course topics with at least `min_items` items from `min_authors` distinct author
    hashes in days 0-2. `coverage_fn(topic_row, as_of)` returns (`covered`|`partial`|`none`,
    matching catalog items). `catalog_source` (`curator`, `csv`, or None when coverage was
    not checked) and `catalog_snapshot` (the CSV's date) are stored in every breakdown.
    Rows already written for `run_id` are replaced. Commits.
    """
    cfg = _cfg(cfg)
    end = datetime.combine(as_of + timedelta(days=1), time(), UTC)
    recent = end - timedelta(days=RECENT)
    start = as_of - timedelta(days=WINDOW - 1)
    topics = con.execute(_EVIDENCE, {"recent": recent, "end": end,
                                     "min_items": cfg["min_items"],
                                     "min_authors": cfg["min_authors"]}).fetchall()
    ids = [t["topic_id"] for t in topics]
    signals: dict[int, list] = {i: [] for i in ids}
    for s in con.execute(_SIGNALS, {"ids": ids, "start": start, "as_of": as_of}):
        signals[s["topic_id"]].append(s)
    items: dict[int, list] = {i: [] for i in ids}
    for it in con.execute(_ITEMS, {"ids": ids, "end": end}):
        items[it["topic_id"]].append(it)

    con.execute("delete from topic_scores where run_id = %s", (run_id,))
    z_min = cfg["urgency"]["z_min"]
    for topic in topics:
        tid = topic["topic_id"]
        evidence = {"items": topic.pop("n_items"), "authors": topic.pop("n_authors")}
        totals, sources = _series(signals[tid], as_of)
        r = sum(totals[-RECENT:])
        lam = sum(totals[:BASELINE]) / BASELINE
        daily = totals[-WEEK:]
        urg = urgency(r, lam, daily, len(sources), cfg)

        prior = topic["prior_year_mentions"]
        n = newness(prior, cfg)

        coverage, coverage_items = coverage_fn(topic, as_of)
        checks = _checks(items[tid], cfg["osi_licences"])
        rel_in = {"teachable": sum(checks.values()) / 3,
                  "learn_intent": learn_intent([plain(i["title"]) for i in items[tid]]),
                  "gap": cfg["gap"][coverage],
                  "demand": 0.0}  # no job-posting signal yet; 0 never penalises
        rel = relevance(**rel_in, cfg=cfg)

        ttype = topic["topic_type"]
        t = cfg["topic_type"][ttype] if ttype else 1.0

        # 7-day means for windows that lie inside the last 28 days; the last one is rate7.
        last28 = totals[-BASELINE:]
        peak28 = max(sum(last28[i:i + WEEK]) / WEEK for i in range(BASELINE - WEEK + 1))
        rate7 = sum(daily) / WEEK
        p_days = sum(1 for d in daily if d > lam + 1)
        stage_in = {"rate7": rate7, "peak28": peak28, "p_days": p_days,
                    "has_docs": checks["docs"], "covered": coverage == "covered"}
        st = stage(len(sources), checks["docs"], evidence["authors"], p_days,
                   stage_in["covered"], rate7, peak28)

        labels = [ttype or "type unknown"]
        if coverage == "covered":
            labels.append("already covered")
        if urg["z"] < z_min:
            labels.append("noise?")
        if prior is None:
            labels.append("prior unknown")

        priority = n * urg["u"] * rel * t
        breakdown = {
            "priority": priority,
            "urgency": {"r": r, "lam": lam, "daily": daily, "n_sources": len(sources),
                        "sources": sorted(sources), **urg},
            "newness": {"prior_year": prior, "n": n},
            "relevance": {**rel_in, "r": rel, "checks": checks,
                          "third_check": "licence" if "licence" in checks else "install"},
            "topic_type": {"type": ttype, "t": t},
            "evidence": evidence,
            "stage_inputs": stage_in,
            "coverage_items": [_jsonable(c) for c in coverage_items],
            "catalog_source": catalog_source,
            "catalog_snapshot": catalog_snapshot,
        }
        con.execute(_INSERT, {
            "run_id": run_id, "topic_id": tid, "as_of": as_of, "priority": priority,
            "n": n, "u": urg["u"], "r": rel, "t": t, "coverage": coverage, "stage": st,
            "labels": labels,
            "breakdown": Jsonb(breakdown, dumps=partial(json.dumps, default=str)),
        })
    con.commit()
    return len(topics)
