"""Labelled backtest: replay past days and measure how early the scout ranks known topics.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §7. The labelled topics are in
backtest/topics.yaml and the replay windows in backtest/windows.yaml. 2024-25 windows cluster
by keyword (`keyword_cluster`), because the model already knows how those topics turned out.
Keyword mode ranks only the labelled topics, so it is a sanity check; the proof is an `--llm`
run on a window after the model's training cutoff.
"""
import re
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import httpx
import yaml
from psycopg import sql

from radar.common.config import load_config
from radar.common.db import connect, migrate
from radar.scout import pipeline
from radar.scout.catalog import BULK_IMPORT, catalog_from_env
from radar.scout.cluster import candidates
from radar.scout.collect import hn, make_client
from radar.scout.text import plain
from radar.scout.topics import create_or_merge

REPO = Path(__file__).resolve().parents[3]
TOPICS_FILE = REPO / "backtest" / "topics.yaml"
WINDOWS_FILE = REPO / "backtest" / "windows.yaml"
REPORT_DIR = REPO / "backtest"
BACKFILL_DAYS = 30
SCHEMA_PREFIX = "bt_"  # replay drops and recreates its schema, so it only touches bt_* ones
MODEL_CUTOFF = date(2026, 7, 1)  # the LLM knows how topics before this turned out
# Backtests score course topics only, so replays skip advisories (and GitHub's 60/h limit).
REPLAY_SOURCES = ("hn",)
RECENT_DAYS = 3  # "days 0-2", as in signals and scoring

WIKIMEDIA = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
             "all-access/user/{article}/daily/{start:%Y%m%d}00/{end:%Y%m%d}00")
# Wikimedia asks API clients for a descriptive User-Agent.
WIKIMEDIA_UA = ("skills-radar-backtest/0.1 (IBM Skills Network topic scout; "
                "https://github.com/kevinAtapattu/skills-radar)")
MAINSTREAM_RATIO = 5
MAINSTREAM_MIN_VIEWS = 500   # a small article's first few hundred views are not "mainstream"
MAINSTREAM_PRIOR_DAYS = 60

JEV = "Jev"
JEV_BAR_DAYS = 5  # spec §7: Jev in the top 5 between 2026-09-15 (early access) and 2026-09-19

STAGES = ("sweet spot", "emerging", "too early", "saturated")
KEYWORD_CAVEAT = ("Keyword mode ranks only the labelled topics; the proof is an --llm run on a "
                  "window after the model's training cutoff.")


def load_topics(path: Path = TOPICS_FILE) -> list[dict]:
    """The entries in a backtest YAML file (YAML dates become `datetime.date`)."""
    return yaml.safe_load(Path(path).read_text())


def matcher(keywords: list[str]) -> re.Pattern:
    """A case-insensitive pattern matching any keyword as whole words ("uv" not in "uvicorn")."""
    alternatives = "|".join(re.escape(k) for k in keywords)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


def llm_warning(end: date) -> str | None:
    """A warning when an `--llm` replay ends before the model's training cutoff, else None."""
    if end >= MODEL_CUTOFF:
        return None
    return (f"warning: the model knows how topics before {MODEL_CUTOFF} turned out, so an "
            f"--llm backtest of a window ending {end} is not a fair proof")


# --- clustering by keyword ---------------------------------------------------------------

def keyword_cluster(con, run_id: int, as_of: date, topics: list[dict],
                    prior_fn: Callable[[list[str], date], int]) -> dict:
    """Assign candidate items to the labelled topic with the longest keyword in their title.

    No LLM. Candidates are the same as for `cluster.cluster` (HN thresholds by `as_of`).
    Perennials are a fallback: they win only when no other entry matches ("Jev for Python
    developers" is Jev). Otherwise the longest matching keyword wins, so "Graph RAG with
    Neo4j" is not taken by "RAG"; ties go to the earlier entry in `topics`. Candidates
    matching nothing are recorded with no topic, like non-tech items. A topic is created on
    its first match, with kind `course`, the entry's optional `type`, and the largest
    `prior_fn([keyword], as_of)` over its keywords (a sum would count shared stories twice).
    Commits. Returns counts like `cluster.cluster`.
    """
    # Sort key: (not a perennial, keyword length, earlier in the yaml); the max wins.
    keywords = [((entry["label"] != "perennial", len(kw), -i), entry, matcher([kw]))
                for i, entry in enumerate(topics) for kw in entry["keywords"]]
    ids = {r["name"]: r["topic_id"] for r in con.execute("select topic_id, name from topics")}
    counts = {"assigned": 0, "created": 0, "dropped": 0, "unassigned": 0}
    for item in candidates(con, run_id, as_of):
        title = plain(item["title"])
        best = max(((rank, entry) for rank, entry, pattern in keywords if pattern.search(title)),
                   key=lambda m: m[0], default=None)
        topic_id = None
        if best is not None:
            entry = best[1]
            topic_id = ids.get(entry["name"])
            if topic_id is None:
                prior = max(prior_fn([kw], as_of) for kw in entry["keywords"])
                topic_id = create_or_merge(
                    con, entry["name"], "Keyword topic from backtest/topics.yaml.", "course",
                    entry.get("type"), as_of, prior)
                ids[entry["name"]] = topic_id
                counts["created"] += 1
        con.execute("insert into item_topics (item_id, topic_id) values (%s, %s)"
                    " on conflict (item_id) do nothing", (item["item_id"], topic_id))
        counts["assigned" if topic_id else "dropped"] += 1
    con.commit()
    return counts


# --- mainstream date (Wikimedia page views) ----------------------------------------------

class Mainstream(NamedTuple):
    day: date | None
    reason: str | None  # "article new" (date unreliable), "no article", or None


def mainstream_date(client: httpx.Client, article: str, start: date, end: date) -> Mainstream:
    """The first day in [start, end] with views > max(5 x prior 60-day median, 500).

    Uses the Wikimedia REST pageviews API (free, keyless); days missing from the reply count
    as 0 views. The reason is "article new" when the article had no views at all in the 60
    days before `start` (its first big day may just be its creation, so the date is
    unreliable) and "no article" when Wikimedia has no data for it (HTTP 404).
    """
    first = start - timedelta(days=MAINSTREAM_PRIOR_DAYS)
    url = WIKIMEDIA.format(article=quote(article.replace(" ", "_"), safe=""), start=first, end=end)
    response = client.get(url, headers={"User-Agent": WIKIMEDIA_UA})
    if response.status_code == 404:
        return Mainstream(None, "no article")
    response.raise_for_status()
    views = {datetime.strptime(i["timestamp"][:8], "%Y%m%d").date(): i["views"]
             for i in response.json().get("items", [])}
    series = [views.get(first + timedelta(days=d), 0) for d in range((end - first).days + 1)]
    reason = None if any(series[:MAINSTREAM_PRIOR_DAYS]) else "article new"
    for i in range(MAINSTREAM_PRIOR_DAYS, len(series)):
        prior = statistics.median(series[i - MAINSTREAM_PRIOR_DAYS:i])
        if series[i] > max(MAINSTREAM_RATIO * prior, MAINSTREAM_MIN_VIEWS):
            return Mainstream(first + timedelta(days=i), reason)
    return Mainstream(None, reason)


def fill_mainstream_dates(topics: list[dict], client: httpx.Client, start: date,
                          days: int = 365) -> list[dict]:
    """Copies of `topics` with a missing `mainstream_date` looked up from `wikipedia`.

    The search starts 60 days before the window `start` (a topic already mainstream when the
    window opens must not count as found early) and ends `days` after it, capped at yesterday
    (UTC). Sets `mainstream_date` and `mainstream_reason`. Entries with a date already, or
    without an article, are returned unchanged.
    """
    search_from = start - timedelta(days=MAINSTREAM_PRIOR_DAYS)
    end = min(start + timedelta(days=days), datetime.now(UTC).date() - timedelta(days=1))
    out = []
    for t in topics:
        t = dict(t)
        if t.get("mainstream_date") is None and t.get("wikipedia") and search_from <= end:
            found = mainstream_date(client, t["wikipedia"], search_from, end)
            t |= {"mainstream_date": found.day, "mainstream_reason": found.reason,
                  "mainstream_source": "wikimedia"}
        out.append(t)
    return out


# --- replay ------------------------------------------------------------------------------

def replay(start: date, end: date, schema: str, topics_path: Path = TOPICS_FILE,
           keyword: bool = True, client: httpx.Client | None = None, url: str | None = None,
           backfill_days: int = BACKFILL_DAYS) -> None:
    """Replay `[start, end]` into a freshly created `schema`: backfill, then `run()` each day.

    The schema is dropped and recreated first, so topics from a later window never leak into
    an earlier day. It must start with `bt_`. Only Hacker News is collected
    (`REPLAY_SOURCES`). `keyword=False` clusters with the LLM.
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
        pipeline.backfill(con, start, days=backfill_days, client=client, cluster_fn=cluster_fn,
                          sources=REPLAY_SOURCES)
        catalog = catalog_from_env(client)  # one catalog (and Curator cache) for every day
        day = start
        while day <= end:
            pipeline.run(con, day, mode="backtest", client=client, cluster_fn=cluster_fn,
                         sources=REPLAY_SOURCES, catalog_fn=lambda _client: catalog)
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


UNDATED = "without a release date"

# Each scored day's catalog, from one score row of the day's latest run (a run's rows share it).
_CATALOG_DAYS = """
select distinct on (r.as_of) r.as_of, s.breakdown->>'catalog_source' as source,
       s.breakdown->>'catalog_snapshot' as snapshot,
       (s.breakdown->>'catalog_undated')::int as undated
from (""" + _DAY_RUNS + """) r
join topic_scores s using (run_id)
order by r.as_of
"""


def catalog_days(con) -> list[str | None]:
    """Per scored day, oldest first: the catalog coverage was checked against
    (`curator` or `csv snapshot <date>`, plus `(N items without a release date)` when
    the catalog had undated items), or None when it was not checked."""
    out = []
    for row in con.execute(_CATALOG_DAYS):
        label = f"csv snapshot {row['snapshot']}" if row["source"] == "csv" else row["source"]
        if label and row["undated"]:
            label += f" ({row['undated']} items {UNDATED})"
        out.append(label)
    return out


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


def _unreliable_leads(rows: list[dict]) -> int:
    """How many of the leads vs mainstream in `rows` use an "article new" mainstream date."""
    return sum(1 for r in rows
               if r["lead_days"] is not None and r.get("mainstream_reason") == "article new")


_HN_ITEMS = """
select item_id, title, author_hash, (created_at at time zone 'UTC')::date as day
from raw_items
where source = 'hn' and created_at >= %(start)s and created_at < %(end)s
"""

_ACTIVITY = """
select item_id, day, comments from item_activity
where item_id = any(%(ids)s) and day <= %(last)s
"""

WHY_MISSED_LEGEND = (
    "m = keyword-matched HN items created in days 0-2; e = of those, cluster candidates "
    "(at least `min_comments` comments by that day, config/sources.yaml); a = distinct "
    "authors among the candidates; c = comments by that day on the matched items.")


def why_missed(con, entries: list[dict], days: list[date]) -> list[dict]:
    """Per entry and day, `(m, e, a, c)` from the replay's own rows (see WHY_MISSED_LEGEND).

    Matching uses the entry's keywords on HN titles, without the cross-entry rules of
    `keyword_cluster`, so it shows what the raw data offered each topic. Everything is
    bounded by each day (items created by it, comments up to it), so computing it after the
    replay gives what each day's run saw. No network calls.
    """
    if not days or not entries:
        return []
    min_comments = load_config("sources")["hn"]["min_comments"]
    start = datetime.combine(days[0] - timedelta(days=RECENT_DAYS - 1), time(), UTC)
    end = datetime.combine(days[-1] + timedelta(days=1), time(), UTC)
    items = con.execute(_HN_ITEMS, {"start": start, "end": end}).fetchall()
    activity = defaultdict(list)
    for a in con.execute(_ACTIVITY, {"ids": [i["item_id"] for i in items], "last": days[-1]}):
        activity[a["item_id"]].append((a["day"], a["comments"]))

    rows = []
    for e in entries:
        pattern = matcher(e["keywords"])
        matched = [i for i in items if pattern.search(plain(i["title"]))]
        cells = {}
        for d in days:
            recent = [i for i in matched
                      if d - timedelta(days=RECENT_DAYS - 1) <= i["day"] <= d]
            comments = {i["item_id"]: sum(n for day, n in activity[i["item_id"]] if day <= d)
                        for i in recent}
            picked = [i for i in recent if comments[i["item_id"]] >= min_comments]
            authors = {i["author_hash"] for i in picked if i["author_hash"]}
            cells[d] = (len(recent), len(picked), len(authors), sum(comments.values()))
        rows.append({"name": e["name"], "label": e["label"], "cells": cells})
    return rows


def _status(label: str, hype: date | None, in_window: bool, hit: bool | None,
            mainstream: date | None) -> str | None:
    if label != "positive":
        return None
    if hype is None:
        return "undated (not in recall)"
    if not in_window:
        return "out of window"
    if not hit:
        return "miss"
    return "hit" if mainstream else "hit (no mainstream bound)"


def evaluate(con, topics: list[dict], k: int = 5) -> dict:
    """Spec §7 metrics for the replay in `con`'s schema against the labelled `topics`.

    A topic's daily rank is the best rank among its matching topics in that day's latest run.
    Recall and lead times use the positives whose `hype_date` lies in the replayed window,
    and each comes with its n. A positive is a hit if it reaches the top `k` before its
    `mainstream_date`; with no mainstream date the hit has "no mainstream bound" and is left
    out of the lead vs mainstream (it still counts for the lead vs our first item). Lead
    times are in days (negative = late). Undated positives get rows but are never in recall.
    """
    days = [r["as_of"] for r in con.execute(_DAY_RUNS)]
    window = [days[0], days[-1]] if days else [None, None]
    ranks: dict[date, dict[int, int]] = {}
    for r in con.execute(_RANKED):
        ranks.setdefault(r["as_of"], {})[r["topic_id"]] = r["rank"]
    known = con.execute("select topic_id, name, aliases from topics").fetchall()

    rows, daily_by_name = [], {}
    for e in topics:
        ids = _topic_ids(e, known)
        daily = {d: min((rk for tid, rk in ranks.get(d, {}).items() if tid in ids), default=None)
                 for d in days}
        daily_by_name[e["name"]] = daily
        listed = [d for d, rk in daily.items() if rk is not None]
        top = [d for d in listed if daily[d] <= k]
        first = top[0] if top else None
        hype, mainstream, ours = e.get("hype_date"), e.get("mainstream_date"), e.get("our_first_item")
        in_window = bool(days and hype and window[0] <= hype <= window[1])
        hit = None
        if e["label"] == "positive" and in_window:
            hit = first is not None and (mainstream is None or first < mainstream)
        rows.append({
            "name": e["name"], "label": e["label"],
            "status": _status(e["label"], hype, in_window, hit, mainstream),
            "in_window": in_window, "hype_date": hype, "mainstream_date": mainstream,
            "mainstream_reason": e.get("mainstream_reason"), "our_first_item": ours,
            "first_top_k": first, "top_k_days": top, "days_in_top_k": len(top),
            "best_rank": min((daily[d] for d in listed), default=None),
            "days_listed": len(listed), "hit": hit,
            "lead_days": (mainstream - first).days if first and mainstream else None,
            "lead_vs_ours": (ours - first).days if first and ours else None,
        })

    scored = [r for r in rows if r["hit"] is not None]
    leads = [r["lead_days"] for r in scored if r["lead_days"] is not None]
    ours = [r["lead_vs_ours"] for r in scored if r["lead_vs_ours"] is not None]
    unreliable = _unreliable_leads(scored)

    # Weak position: days on which a weak topic ranks above every in-window positive.
    weak_days = None
    if scored:
        weak = [r["name"] for r in rows if r["label"] == "weak"]
        weak_days = 0
        for d in days:
            best_positive = min((daily_by_name[r["name"]][d] for r in scored
                                 if daily_by_name[r["name"]][d] is not None),
                                default=float("inf"))
            weak_days += any(daily_by_name[w][d] is not None and daily_by_name[w][d] < best_positive
                             for w in weak)

    jev_bar = jev_days = None
    jev = next((r for r in rows if r["name"] == JEV and r["in_window"]), None)
    if jev is not None:
        jev_days = [jev["hype_date"], jev["hype_date"] + timedelta(days=JEV_BAR_DAYS - 1)]
        jev_bar = any(jev_days[0] <= d <= jev_days[1] for d in jev["top_k_days"])

    diagnosed = [e for e, r in zip(topics, rows) if r["hit"] is not None or e["label"] == "weak"]
    return {
        "k": k,
        "window": window,
        "days": len(days),
        "why_missed": why_missed(con, diagnosed, days),
        "scored_per_day": {d: len(ranks.get(d, {})) for d in days},
        "positives_in_window": [r["name"] for r in scored],
        "recall_at_k": sum(r["hit"] for r in scored) / len(scored) if scored else None,
        "recall_n": len(scored),
        "hits_without_mainstream_bound": [r["name"] for r in scored
                                          if r["status"] == "hit (no mainstream bound)"],
        "median_lead_days": _median(leads),
        "lead_n": len(leads),
        "lead_unreliable": unreliable,
        "median_lead_vs_ours": _median(ours),
        "lead_vs_ours_n": len(ours),
        "decoy_days_in_top_k": {r["name"]: r["days_in_top_k"] for r in rows
                                if r["label"] == "decoy"},
        "perennial_days_in_top_k": {r["name"]: r["days_in_top_k"] for r in rows
                                    if r["label"] == "perennial"},
        "weak_days_above_positives": weak_days,
        "weak_n": len(days) if weak_days is not None else 0,
        "jev_bar": jev_bar,
        "jev_bar_days": jev_days,
        "per_topic": rows,
    }


def aggregate(results: list[dict]) -> dict:
    """Pool per-window `evaluate` results into one set of metrics, with n for each.

    `results` rows have `name` (the window), `start`, `end`, `schema` and `metrics`.
    """
    ks = {r["metrics"]["k"] for r in results}
    if len(ks) != 1:
        raise ValueError(f"windows were evaluated with different k: {sorted(ks)}")
    rows = [(r["name"], row) for r in results for row in r["metrics"]["per_topic"]]
    scored = [row for _, row in rows if row["hit"] is not None]
    leads = [row["lead_days"] for row in scored if row["lead_days"] is not None]
    ours = [row["lead_vs_ours"] for row in scored if row["lead_vs_ours"] is not None]

    def pooled(key: str) -> dict[str, int]:
        total: Counter = Counter()
        for r in results:
            total.update(r["metrics"][key])
        return dict(total)

    weak = [r["metrics"] for r in results if r["metrics"]["weak_days_above_positives"] is not None]
    jev = next((r["metrics"] for r in results if r["metrics"]["jev_bar"] is not None), None)
    undated: dict[str, dict] = {}
    for window, row in rows:
        if row["status"] == "undated (not in recall)":
            undated.setdefault(row["name"], {})[window] = row["best_rank"]
    return {
        "k": ks.pop(),
        "days": sum(r["metrics"]["days"] for r in results),
        "recall_at_k": sum(row["hit"] for row in scored) / len(scored) if scored else None,
        "recall_n": len(scored),
        "hits_without_mainstream_bound": [f"{row['name']} ({w})" for w, row in rows
                                          if row["status"] == "hit (no mainstream bound)"],
        "median_lead_days": _median(leads),
        "lead_n": len(leads),
        "lead_unreliable": _unreliable_leads(scored),
        "median_lead_vs_ours": _median(ours),
        "lead_vs_ours_n": len(ours),
        "decoy_days_in_top_k": pooled("decoy_days_in_top_k"),
        "perennial_days_in_top_k": pooled("perennial_days_in_top_k"),
        "weak_days_above_positives": sum(m["weak_days_above_positives"] for m in weak)
        if weak else None,
        "weak_n": sum(m["weak_n"] for m in weak),
        "jev_bar": jev["jev_bar"] if jev else None,
        "jev_bar_days": jev["jev_bar_days"] if jev else None,
        "undated": undated,
        "catalog": [day for r in results for day in r["metrics"].get("catalog") or []],
    }


# --- report ------------------------------------------------------------------------------

def _fmt(x) -> str:
    if x is None:
        return "–"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, float):
        return f"{x:.3f}"
    if isinstance(x, list):
        return ", ".join(_fmt(v) for v in x) or "none"
    return str(x)


def _table(header: list[str], rows: list[list]) -> list[str]:
    return (["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
            + ["| " + " | ".join(_fmt(c) for c in row) + " |" for row in rows])


def _result(ok: bool | None) -> str:
    return "n/a" if ok is None else "PASS" if ok else "FAIL"


def _lead_n(m: dict) -> str:
    """n for the lead vs mainstream, with how many of those dates are unreliable."""
    return f"{m['lead_n']} ({m['lead_unreliable']} unreliable)"


def _metrics_table(m: dict) -> list[str]:
    k = m["k"]
    return _table(["metric", "value", "n"], [
        [f"recall@{k}", m["recall_at_k"], m["recall_n"]],
        ["hits with no mainstream bound", m["hits_without_mainstream_bound"],
         len(m["hits_without_mainstream_bound"])],
        ["median lead vs mainstream (days)", m["median_lead_days"], _lead_n(m)],
        ["median lead vs our first item (days)", m["median_lead_vs_ours"], m["lead_vs_ours_n"]],
        ["weak days ranked above every positive", m["weak_days_above_positives"], m["weak_n"]],
        *[[f"decoy days in top {k}: {n}", v, m["days"]]
          for n, v in m["decoy_days_in_top_k"].items()],
        *[[f"perennial days in top {k}: {n}", v, m["days"]]
          for n, v in m["perennial_days_in_top_k"].items()],
    ])


def _pass_bar(m: dict, keyword_mode: bool) -> list[str]:
    """The spec §7 starting pass bars, with n, and the keyword-mode caveat beside them."""
    k = m["k"]
    decoys, perennials = m["decoy_days_in_top_k"], m["perennial_days_in_top_k"]
    recall, lead, weak = m["recall_at_k"], m["median_lead_days"], m["weak_days_above_positives"]
    rows = [
        [f"recall@{k} >= 60%", recall, m["recall_n"],
         _result(None if recall is None else recall >= 0.6)],
        ["median lead >= 14 days before mainstream", lead, _lead_n(m),
         _result(None if lead is None else lead >= 14)],
        [f"perennial days in top {k} = 0", sum(perennials.values()), m["days"],
         _result(sum(perennials.values()) == 0)],
        [f"each decoy in top {k} for <= 2 days", max(decoys.values(), default=0), m["days"],
         _result(all(v <= 2 for v in decoys.values()))],
        ["weak days ranked above every positive (target 0)", weak, m["weak_n"],
         _result(None if weak is None else weak == 0)],
    ]
    if m["jev_bar"] is not None:
        a, b = m["jev_bar_days"]
        rows.append([f"Jev in top {k} on any day {a}..{b}", None, None, _result(m["jev_bar"])])
    lines = ["## Pass bar (spec §7, starting values)", ""]
    if keyword_mode:
        lines += [f"> **{KEYWORD_CAVEAT}**", ""]
    return lines + _table(["check", "value", "n", "result"], rows)


def _catalog_note(catalog: list[str | None] | None) -> list[str]:
    """Which catalog coverage was checked against (see `catalog_days`), and on how many days."""
    checked = sorted({c for c in catalog or [] if c})
    if not checked:
        return ["> **Catalog coverage not checked**: every topic was scored with coverage "
                "`none` (gap 1.0), so already-covered topics are not ranked down.", ""]
    note = f"> **Catalog: {', '.join(checked)}**. "
    if any(UNDATED in c for c in checked):
        note += ("Some catalog items had no release date and count on every day, so coverage "
                 "reflects today's catalog, not the catalog as it was on each day.")
    else:
        note += (f"Items first released after a day are ignored on that day; items first "
                 f"released in the {BULK_IMPORT} bulk import count on every day.")
    unchecked = sum(1 for c in catalog if c is None)
    if unchecked:
        note += (f" Coverage was not checked on {unchecked} of {len(catalog)} scored days "
                 "(catalog error; scored with coverage `none`).")
    return [note, ""]


def _header(title: str, context: dict | None, catalog: list[str | None] | None) -> list[str]:
    lines = [f"# {title}", ""]
    lines += [f"- {key}: {_fmt(value)}" for key, value in (context or {}).items()]
    if context:
        lines.append("")
    return lines + _catalog_note(catalog)


def _mainstream_cell(row: dict) -> str:
    cell = _fmt(row["mainstream_date"])
    if row.get("mainstream_reason") == "article new" and row["mainstream_date"]:
        cell += " (unreliable: article new)"
    return cell


def write_report(metrics: dict, daily_top: list[dict], path: Path,
                 catalog: list[str | None] | None = None, context: dict | None = None,
                 keyword_mode: bool = False) -> None:
    """Write one window's markdown report: metrics with n, pass bar, per topic, stages, top 10.

    `catalog` is `catalog_days()` of the replay; None or all-None says coverage was not checked.
    """
    m = metrics
    lines = _header("Scout backtest report", context, catalog)
    lines += [f"- window: {_fmt(m['window'][0])} to {_fmt(m['window'][1])} ({m['days']} days)",
              f"- positives in window: {_fmt(m['positives_in_window'])}", ""]
    lines += ["## Metrics", ""] + _metrics_table(m) + [""]
    lines += _pass_bar(m, keyword_mode)

    lines += ["", "## Per topic", ""]
    cols = ["name", "label", "status", "hype_date", "mainstream_date", "our_first_item",
            "first_top_k", "days_in_top_k", "best_rank", "days_listed", "lead_days",
            "lead_vs_ours"]
    lines += _table(cols, [[_mainstream_cell(r) if c == "mainstream_date" else r[c]
                            for c in cols] for r in m["per_topic"]])

    if m.get("why_missed"):
        wdays = list(m["why_missed"][0]["cells"])
        lines += ["", "## Why missed (per day: m/e/a/c)", "", WHY_MISSED_LEGEND, ""]
        lines += _table(["topic", "label", *(f"{d:%m-%d}" for d in wdays)],
                        [[w["name"], w["label"], *("/".join(map(str, w["cells"][d]))
                                                   for d in wdays)]
                         for w in m["why_missed"]])

    days = sorted({r["as_of"] for r in daily_top})
    by_day = {d: Counter(r["stage"] for r in daily_top if r["as_of"] == d) for d in days}
    extra = sorted({s for c in by_day.values() for s in c} - set(STAGES))
    stages = [*STAGES, *extra]
    lines += ["", "## Topics scored and stage distribution in the daily top 10", ""]
    lines += _table(["day", "topics scored", *stages],
                    [[d, m["scored_per_day"].get(d), *(by_day[d][s] for s in stages)]
                     for d in days])

    lines += ["", "## Daily top 10", ""]
    for d in days:
        lines += [f"### {d}", ""]
        lines += _table(["rank", "topic", "priority", "N", "U", "R", "T", "stage", "labels"],
                        [[r["rank"], r["name"], r["priority"], r["n"], r["u"], r["r"], r["t"],
                          r["stage"], ", ".join(r["labels"] or [])]
                         for r in daily_top if r["as_of"] == d])
        lines.append("")
    _write(path, lines)


def write_aggregate_report(agg: dict, results: list[dict], path: Path,
                           keyword_mode: bool = False) -> None:
    """Write the report pooling every window: metrics with n, pass bar, windows, positives.

    The catalog note uses `agg["catalog"]` (every window's `catalog_days`).
    """
    k = agg["k"]
    lines = _header("Scout backtest: all windows", None, agg.get("catalog"))
    lines += ["## Pooled metrics", ""] + _metrics_table(agg) + [""]
    lines += _pass_bar(agg, keyword_mode)

    lines += ["", "## Windows", ""]
    rows = []
    for r in results:
        m = r["metrics"]
        scored = list(m["scored_per_day"].values())
        rows.append([r["name"], f"{r['start']}..{r['end']}", r["schema"], m["days"],
                     m["recall_n"], m["recall_at_k"],
                     f"{min(scored)}..{max(scored)}" if scored else None])
    lines += _table(["window", "dates", "schema", "days", "positives in window",
                     f"recall@{k}", "topics scored per day"], rows)

    lines += ["", "## Dated positives in their windows", ""]
    lines += _table(["window", "positive", "status", f"first top {k}", "mainstream",
                     "lead (days)", "lead vs ours (days)"],
                    [[r["name"], row["name"], row["status"], row["first_top_k"],
                      _mainstream_cell(row), row["lead_days"], row["lead_vs_ours"]]
                     for r in results for row in r["metrics"]["per_topic"]
                     if row["hit"] is not None])

    names = [r["name"] for r in results]
    lines += ["", "## Undated positives (best rank per window)", ""]
    lines += _table(["undated positive (not in recall)", *names],
                    [[topic, *(ranks.get(w) for w in names)]
                     for topic, ranks in agg["undated"].items()])
    _write(path, lines)


def _write(path: Path, lines: list[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n")


# --- commands ------------------------------------------------------------------------------

def run_backtest(start: date, end: date, schema: str | None = None, keyword: bool = True,
                 topics_path: Path = TOPICS_FILE, report_path: Path | None = None,
                 url: str | None = None) -> dict:
    """Replay `[start, end]`, evaluate it and write its report; return the metrics.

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
        metrics["catalog"] = catalog_days(con)
        top = daily_top(con)
    finally:
        con.close()
    filled = sorted(t["name"] for t in topics if t.get("mainstream_source") == "wikimedia"
                    and t["mainstream_date"] is not None)
    write_report(metrics, top, report_path or REPORT_DIR / f"report_{schema}.md",
                 catalog=metrics["catalog"], keyword_mode=keyword, context={
                     "schema": schema,
                     "clustering": "keyword (backtest/topics.yaml)" if keyword else "LLM",
                     "mainstream dates from Wikimedia this run": ", ".join(filled) or "none",
                 })
    return metrics


def run_all(windows_path: Path = WINDOWS_FILE, keyword: bool = True,
            topics_path: Path = TOPICS_FILE, report_path: Path | None = None,
            url: str | None = None, names: list[str] | None = None) -> dict:
    """Replay every window in `windows_path`, each in schema `bt_<name>`, and pool the results.

    `names` limits the run to those windows (an unknown name raises before anything runs).
    Each window also gets its own report. The pooled report goes to backtest/report_all.md
    by default. Returns the pooled metrics.
    """
    windows = load_topics(windows_path)
    if names is not None:
        if unknown := sorted(set(names) - {w["name"] for w in windows}):
            raise ValueError(f"unknown windows {unknown}; see {windows_path}")
        windows = [w for w in windows if w["name"] in names]
    results = []
    for w in windows:
        if not keyword and (warning := llm_warning(w["end"])):
            print(warning, file=sys.stderr)
        schema = f"{SCHEMA_PREFIX}{w['name']}"
        metrics = run_backtest(w["start"], w["end"], schema=schema, keyword=keyword,
                               topics_path=topics_path, url=url)
        results.append({"name": w["name"], "start": w["start"], "end": w["end"],
                        "schema": schema, "metrics": metrics})
    agg = aggregate(results)
    write_aggregate_report(agg, results, report_path or REPORT_DIR / "report_all.md",
                           keyword_mode=keyword)
    return agg
