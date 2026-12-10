"""Labelled backtest: replay past days and measure how early the scout ranks known topics.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §7. The labelled topics are in
backtest/topics.yaml. 2024-25 windows cluster by keyword (`keyword_cluster`), because the
model already knows how those topics turned out; LLM clustering is used only with `--llm`.
"""
import re
import statistics
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import quote

import httpx
import yaml
from psycopg import sql

from radar.common.db import connect, migrate
from radar.scout import pipeline
from radar.scout.cluster import candidates
from radar.scout.collect import hn, make_client
from radar.scout.text import plain
from radar.scout.topics import create_or_merge

REPO = Path(__file__).resolve().parents[3]
TOPICS_FILE = REPO / "backtest" / "topics.yaml"
REPORT_DIR = REPO / "backtest"
BACKFILL_DAYS = 30
SCHEMA_PREFIX = "bt_"  # replay drops and recreates its schema, so it only touches bt_* ones

WIKIMEDIA = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
             "all-access/user/{article}/daily/{start:%Y%m%d}00/{end:%Y%m%d}00")
# Wikimedia asks API clients for a descriptive User-Agent.
WIKIMEDIA_UA = ("skills-radar-backtest/0.1 (IBM Skills Network topic scout; "
                "https://github.com/kevinAtapattu/skills-radar)")
MAINSTREAM_RATIO = 5
MAINSTREAM_PRIOR_DAYS = 60

STAGES = ("sweet spot", "emerging", "too early", "saturated")


def load_topics(path: Path = TOPICS_FILE) -> list[dict]:
    """The labelled topics in `path` (YAML dates become `datetime.date`)."""
    return yaml.safe_load(Path(path).read_text())


def matcher(keywords: list[str]) -> re.Pattern:
    """A case-insensitive pattern matching any keyword as whole words ("uv" not in "uvicorn")."""
    alternatives = "|".join(re.escape(k) for k in keywords)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


# --- clustering by keyword ---------------------------------------------------------------

def keyword_cluster(con, run_id: int, as_of: date, topics: list[dict],
                    prior_fn: Callable[[list[str], date], int]) -> dict:
    """Assign candidate items to the labelled topic whose keywords match their title. No LLM.

    Candidates are the same as for `cluster.cluster` (HN thresholds by `as_of`). An item goes
    to the first entry in `topics` with a matching keyword; candidates matching none are
    recorded with no topic, like non-tech items. A topic is created on its first match, with
    kind `course`, the entry's optional `type`, and `prior_fn(keywords, as_of)` as its
    prior-year mentions. Commits. Returns counts like `cluster.cluster`.
    """
    patterns = [(t, matcher(t["keywords"])) for t in topics]
    ids = {r["name"]: r["topic_id"] for r in con.execute("select topic_id, name from topics")}
    counts = {"assigned": 0, "created": 0, "dropped": 0, "unassigned": 0}
    for item in candidates(con, run_id, as_of):
        title = plain(item["title"])
        entry = next((t for t, p in patterns if p.search(title)), None)
        topic_id = None
        if entry is not None:
            topic_id = ids.get(entry["name"])
            if topic_id is None:
                topic_id = create_or_merge(
                    con, entry["name"], "Keyword topic from backtest/topics.yaml.", "course",
                    entry.get("type"), as_of, prior_fn(entry["keywords"], as_of))
                ids[entry["name"]] = topic_id
                counts["created"] += 1
        con.execute("insert into item_topics (item_id, topic_id) values (%s, %s)"
                    " on conflict (item_id) do nothing", (item["item_id"], topic_id))
        counts["assigned" if topic_id else "dropped"] += 1
    con.commit()
    return counts


# --- mainstream date (Wikimedia page views) ----------------------------------------------

def mainstream_date(client: httpx.Client, article: str, start: date, end: date) -> date | None:
    """The first day in [start, end] whose views exceed 5x the median of the previous 60 days.

    Uses the Wikimedia REST pageviews API (free, keyless). Days missing from the reply count
    as 0 views. Returns None when no day qualifies or the article has no data (HTTP 404).
    """
    first = start - timedelta(days=MAINSTREAM_PRIOR_DAYS)
    url = WIKIMEDIA.format(article=quote(article.replace(" ", "_"), safe=""), start=first, end=end)
    response = client.get(url, headers={"User-Agent": WIKIMEDIA_UA})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    views = {datetime.strptime(i["timestamp"][:8], "%Y%m%d").date(): i["views"]
             for i in response.json().get("items", [])}
    series = [views.get(first + timedelta(days=d), 0) for d in range((end - first).days + 1)]
    for i in range(MAINSTREAM_PRIOR_DAYS, len(series)):
        if series[i] > MAINSTREAM_RATIO * statistics.median(series[i - MAINSTREAM_PRIOR_DAYS:i]):
            return first + timedelta(days=i)
    return None


def fill_mainstream_dates(topics: list[dict], client: httpx.Client, start: date,
                          days: int = 365) -> list[dict]:
    """Copies of `topics` with a missing `mainstream_date` looked up from `wikipedia`.

    Searches [start, start + days], capped at yesterday (UTC). Entries with a date already,
    or without an article, are returned unchanged.
    """
    end = min(start + timedelta(days=days), datetime.now(UTC).date() - timedelta(days=1))
    out = []
    for t in topics:
        t = dict(t)
        if t.get("mainstream_date") is None and t.get("wikipedia") and start <= end:
            t["mainstream_date"] = mainstream_date(client, t["wikipedia"], start, end)
            t["mainstream_source"] = "wikimedia"
        out.append(t)
    return out


# --- replay ------------------------------------------------------------------------------

def replay(start: date, end: date, schema: str, topics_path: Path = TOPICS_FILE,
           keyword: bool = True, client: httpx.Client | None = None, url: str | None = None,
           backfill_days: int = BACKFILL_DAYS) -> None:
    """Replay `[start, end]` into a freshly created `schema`: backfill, then `run()` each day.

    The schema is dropped and recreated first, so topics from a later window never leak into
    an earlier day. It must start with `bt_`. `keyword=False` clusters with the LLM.
    """
    if not schema.startswith(SCHEMA_PREFIX):
        raise ValueError(f"backtest schema must start with {SCHEMA_PREFIX!r}, got {schema!r}")
    if end < start:
        raise ValueError(f"end {end} is before start {start}")
    con = connect(url)
    con.execute(sql.SQL("drop schema if exists {} cascade").format(sql.Identifier(schema)))
    con.commit()
    con.close()

    own_client = client is None
    client = client or make_client()
    con = connect(url, schema)
    try:
        migrate(con)
        if keyword:
            def prior_fn(terms: list[str], as_of: date) -> int:
                return hn.prior_mentions(client, terms, as_of)
            cluster_fn = partial(keyword_cluster, topics=load_topics(topics_path),
                                 prior_fn=prior_fn)
        else:
            cluster_fn = pipeline.default_cluster_fn(client)
        pipeline.backfill(con, start, days=backfill_days, client=client, cluster_fn=cluster_fn)
        day = start
        while day <= end:
            pipeline.run(con, day, mode="backtest", client=client, cluster_fn=cluster_fn)
            day += timedelta(days=1)
    finally:
        con.close()
        if own_client:
            client.close()


# --- metrics -----------------------------------------------------------------------------

# The latest scoring run per day (a re-run of a day replaces the earlier one).
_DAY_RUNS = """
select distinct on (as_of) run_id, as_of from runs
where mode <> 'backfill' order by as_of, run_id desc
"""

_RANKED = """
select r.as_of, s.topic_id, t.name, s.priority, s.n, s.u, s.r, s.t, s.stage, s.labels,
       s.coverage,
       row_number() over (partition by r.as_of order by s.priority desc, s.topic_id) as rank
from (""" + _DAY_RUNS + """) r
join topic_scores s using (run_id)
join topics t using (topic_id)
order by r.as_of, rank
"""


def daily_top(con, n: int = 10) -> list[dict]:
    """The top `n` topics of each day's latest run, with their score parts, oldest day first."""
    return [r for r in con.execute(_RANKED) if r["rank"] <= n]


def _median(values: list) -> float | None:
    return float(statistics.median(values)) if values else None


def _topic_ids(entry: dict, topics: list[dict]) -> set[int]:
    """Topics that are `entry`: the one with its name, else any whose name or alias matches."""
    exact = {t["topic_id"] for t in topics if t["name"] == entry["name"]}
    if exact:
        return exact
    pattern = matcher(entry["keywords"])
    return {t["topic_id"] for t in topics
            if any(pattern.search(n) for n in [t["name"], *(t["aliases"] or [])])}


def evaluate(con, topics: list[dict], k: int = 5) -> dict:
    """Spec §7 metrics for the replay in `con`'s schema against the labelled `topics`.

    A topic's daily rank is the best rank among its matching topics in that day's latest run.
    Recall and lead times use the positives whose `hype_date` lies in the replayed window. A
    positive is a hit if it reaches the top `k` before its `mainstream_date` (any day when
    that is unknown). Lead times are in days (negative = late) and use every in-window
    positive that reached the top `k`.
    """
    days = [r["as_of"] for r in con.execute(_DAY_RUNS)]
    window = [days[0], days[-1]] if days else [None, None]
    ranks: dict[date, dict[int, int]] = {}
    for r in con.execute(_RANKED):
        ranks.setdefault(r["as_of"], {})[r["topic_id"]] = r["rank"]
    known = con.execute("select topic_id, name, aliases from topics").fetchall()

    rows = []
    for e in topics:
        ids = _topic_ids(e, known)
        daily = {d: min((rk for tid, rk in ranks.get(d, {}).items() if tid in ids), default=None)
                 for d in days}
        listed = [d for d, rk in daily.items() if rk is not None]
        top = [d for d in listed if daily[d] <= k]
        first = top[0] if top else None
        hype, mainstream, ours = e.get("hype_date"), e.get("mainstream_date"), e.get("our_first_item")
        in_window = bool(days and hype and window[0] <= hype <= window[1])
        hit = None
        if e["label"] == "positive" and in_window:
            hit = first is not None and (mainstream is None or first < mainstream)
        rows.append({
            "name": e["name"], "label": e["label"], "in_window": in_window,
            "hype_date": hype, "mainstream_date": mainstream, "our_first_item": ours,
            "first_top_k": first, "days_in_top_k": len(top),
            "best_rank": min((daily[d] for d in listed), default=None),
            "days_listed": len(listed), "hit": hit,
            "lead_days": (mainstream - first).days if first and mainstream else None,
            "lead_vs_ours": (ours - first).days if first and ours else None,
        })

    scored = [r for r in rows if r["hit"] is not None]
    return {
        "k": k,
        "window": window,
        "days": len(days),
        "positives_in_window": [r["name"] for r in scored],
        "recall_at_k": sum(r["hit"] for r in scored) / len(scored) if scored else None,
        "median_lead_days": _median([r["lead_days"] for r in scored
                                     if r["lead_days"] is not None]),
        "median_lead_vs_ours": _median([r["lead_vs_ours"] for r in scored
                                        if r["lead_vs_ours"] is not None]),
        "decoy_days_in_top_k": {r["name"]: r["days_in_top_k"] for r in rows
                                if r["label"] == "decoy"},
        "perennial_days_in_top_k": {r["name"]: r["days_in_top_k"] for r in rows
                                    if r["label"] == "perennial"},
        "per_topic": rows,
    }


# --- report ------------------------------------------------------------------------------

def _fmt(x) -> str:
    if x is None:
        return "–"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, float):
        return f"{x:.3f}"
    return str(x)


def _table(header: list[str], rows: list[list]) -> list[str]:
    return (["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
            + ["| " + " | ".join(_fmt(c) for c in row) + " |" for row in rows])


def _pass_bar(m: dict) -> list[list]:
    """The spec §7 starting pass bars this replay can check, as [check, result, pass?] rows."""
    k = m["k"]
    decoys, perennials = m["decoy_days_in_top_k"], m["perennial_days_in_top_k"]
    rows = [
        [f"recall@{k} >= 60%", m["recall_at_k"],
         None if m["recall_at_k"] is None else m["recall_at_k"] >= 0.6],
        ["median lead >= 14 days before mainstream", m["median_lead_days"],
         None if m["median_lead_days"] is None else m["median_lead_days"] >= 14],
        [f"perennial days in top {k} = 0", sum(perennials.values()),
         sum(perennials.values()) == 0],
        [f"each decoy in top {k} for <= 2 days", max(decoys.values(), default=0),
         all(v <= 2 for v in decoys.values())],
    ]
    return rows


def write_report(metrics: dict, daily_top: list[dict], path: Path,
                 coverage_checked: bool = False, context: dict | None = None) -> None:
    """Write the markdown report: metrics, pass bars, per-topic rows, stages, daily top 10."""
    m, k = metrics, metrics["k"]
    lines = ["# Scout backtest report", ""]
    lines += [f"- {key}: {_fmt(value)}" for key, value in (context or {}).items()]
    lines += [f"- window: {_fmt(m['window'][0])} to {_fmt(m['window'][1])} ({m['days']} days)",
              f"- positives in window: {', '.join(m['positives_in_window']) or 'none'}", ""]
    if not coverage_checked:
        lines += ["> **Catalog coverage not checked**: every topic was scored with coverage "
                  "`none` (gap 1.0), so already-covered topics are not ranked down.", ""]

    lines += ["## Metrics", ""]
    lines += _table(["metric", "value"], [
        [f"recall@{k}", m["recall_at_k"]],
        ["median lead vs mainstream (days)", m["median_lead_days"]],
        ["median lead vs our first item (days)", m["median_lead_vs_ours"]],
        *[[f"decoy days in top {k}: {n}", v] for n, v in m["decoy_days_in_top_k"].items()],
        *[[f"perennial days in top {k}: {n}", v] for n, v in m["perennial_days_in_top_k"].items()],
    ])
    lines += ["", "## Pass bar (spec §7, starting values)", ""]
    lines += _table(["check", "value", "pass"], _pass_bar(m))

    lines += ["", "## Per topic", ""]
    cols = ["name", "label", "in_window", "hype_date", "mainstream_date", "our_first_item",
            "first_top_k", "days_in_top_k", "best_rank", "days_listed", "hit", "lead_days",
            "lead_vs_ours"]
    lines += _table(cols, [[r[c] for c in cols] for r in m["per_topic"]])

    days = sorted({r["as_of"] for r in daily_top})
    by_day = {d: Counter(r["stage"] for r in daily_top if r["as_of"] == d) for d in days}
    extra = sorted({s for c in by_day.values() for s in c} - set(STAGES))
    stages = [*STAGES, *extra]
    lines += ["", "## Stage distribution in the daily top 10", ""]
    lines += _table(["day", *stages], [[d, *(by_day[d][s] for s in stages)] for d in days])

    lines += ["", "## Daily top 10", ""]
    for d in days:
        lines += [f"### {d}", ""]
        lines += _table(["rank", "topic", "priority", "N", "U", "R", "T", "stage", "labels"],
                        [[r["rank"], r["name"], r["priority"], r["n"], r["u"], r["r"], r["t"],
                          r["stage"], ", ".join(r["labels"] or [])]
                         for r in daily_top if r["as_of"] == d])
        lines.append("")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n")


def run_backtest(start: date, end: date, schema: str | None = None, keyword: bool = True,
                 topics_path: Path = TOPICS_FILE, report_path: Path | None = None,
                 url: str | None = None) -> dict:
    """Replay `[start, end]`, evaluate it and write the report; return the metrics.

    Missing mainstream dates are looked up from Wikimedia for this report only (the YAML
    file is not changed). The report goes to backtest/report_<schema>.md by default.
    """
    schema = schema or f"{SCHEMA_PREFIX}{start:%Y%m%d}_{end:%Y%m%d}"
    replay(start, end, schema, topics_path, keyword=keyword, url=url)
    with make_client() as client:
        topics = fill_mainstream_dates(load_topics(topics_path), client, start)
    con = connect(url, schema)
    try:
        metrics = evaluate(con, topics)
        top = daily_top(con)
    finally:
        con.close()
    filled = sorted(t["name"] for t in topics if t.get("mainstream_source") == "wikimedia"
                    and t["mainstream_date"] is not None)
    write_report(metrics, top, report_path or REPORT_DIR / f"report_{schema}.md", context={
        "schema": schema,
        "clustering": "keyword (backtest/topics.yaml)" if keyword else "LLM",
        "mainstream dates from Wikimedia this run": ", ".join(filled) or "none",
    })
    return metrics
