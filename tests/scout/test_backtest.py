"""Labelled backtest: keyword clustering, mainstream dates, metrics, replay and the report.

Synthetic rows and mocked HTTP only; no network.
"""
import uuid
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path

import httpx
import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

from radar.common.db import connect
from radar.scout import backtest, cli
from radar.scout import cluster as cluster_mod
from radar.scout.collect import enabled_sources
from radar.scout.items import RawItem, save_activity, save_items
from radar.scout.runs import start_run
from radar.scout.topics import canonical, load_aliases, match_topic

REPO = Path(__file__).resolve().parents[2]
AS_OF = date(2024, 11, 25)
D = [date(2024, 11, 1) + timedelta(days=i) for i in range(5)]


def _story(db, run_id, ext, title, comments=15, day=AS_OF):
    created = datetime.combine(day, time(12), UTC)
    save_items(db, run_id, [RawItem(source="hn", external_id=ext, url=f"https://e.com/{ext}",
                                    title=title, text="", created_at=created, metrics={},
                                    author_hash=f"a{ext}")])
    if comments:
        save_activity(db, [("hn", ext, day, comments)])
    return db.execute("select item_id from raw_items where external_id = %s",
                      (ext,)).fetchone()["item_id"]


def _topic_of(db, item_id):
    row = db.execute("select t.name from item_topics it left join topics t using (topic_id)"
                     " where it.item_id = %s", (item_id,)).fetchone()
    return "unassigned" if row is None else row["name"]


ENTRIES = [
    {"name": "uv", "label": "positive", "keywords": ["uv"], "type": "framework_tool"},
    {"name": "MCP", "label": "positive", "keywords": ["Model Context Protocol", "MCP server"]},
    {"name": "Python", "label": "perennial", "keywords": ["Python"]},
]


def test_keyword_cluster_matches_word_boundaries(db):
    run_id = start_run(db, AS_OF, "backtest")
    ids = {
        "uv": _story(db, run_id, "1", "Why uv is so fast"),
        "UV": _story(db, run_id, "2", "UV: an extremely fast package manager"),
        "uvicorn": _story(db, run_id, "3", "uvicorn 1.0 released"),
        "mcp": _story(db, run_id, "4", "Introducing the Model Context Protocol"),
        "mcp server": _story(db, run_id, "5", "I built an mcp server for my fridge"),
        "other": _story(db, run_id, "6", "A pelican riding a bicycle"),
        "quiet": _story(db, run_id, "7", "uv for beginners", comments=0),
    }
    db.commit()
    priors = []

    def prior_fn(terms, before):
        priors.append((terms, before))
        return 3

    out = backtest.keyword_cluster(db, run_id, AS_OF, ENTRIES, prior_fn)

    assert {k: _topic_of(db, v) for k, v in ids.items()} == {
        "uv": "uv",
        "UV": "uv",          # case-insensitive
        "uvicorn": None,     # word boundary: "uv" is not in "uvicorn"; recorded as no topic
        "mcp": "MCP",
        "mcp server": "MCP",
        "other": None,
        "quiet": "unassigned",  # below the comment threshold: waits for a later day
    }
    assert out == {"assigned": 4, "created": 2, "dropped": 2, "unassigned": 0}
    topics = {r["name"]: r for r in db.execute("select * from topics")}
    assert topics["uv"]["kind"] == "course" and topics["uv"]["topic_type"] == "framework_tool"
    assert topics["MCP"]["topic_type"] is None
    assert topics["uv"]["prior_year_mentions"] == 3 and topics["uv"]["first_seen"] == AS_OF
    # One prior count per keyword (the topic keeps the largest).
    assert sorted(priors) == [(["MCP server"], AS_OF), (["Model Context Protocol"], AS_OF),
                              (["uv"], AS_OF)]

    # A later day reuses the topics and only takes new candidates.
    later = _story(db, run_id, "8", "uv 0.5 is out", day=AS_OF + timedelta(days=1))
    db.commit()
    out = backtest.keyword_cluster(db, run_id, AS_OF + timedelta(days=1), ENTRIES, prior_fn)
    assert out == {"assigned": 1, "created": 0, "dropped": 0, "unassigned": 0}
    assert _topic_of(db, later) == "uv" and len(priors) == 3


def test_keyword_cluster_prefers_the_longest_keyword_with_the_real_topics(db):
    """No shadowing: the most specific keyword wins, whatever the yaml order."""
    topics = backtest.load_topics(REPO / "backtest" / "topics.yaml")
    run_id = start_run(db, AS_OF, "backtest")
    titles = {
        "vibe coding with Claude Code": "vibe coding",  # tie on length: non-positive first
        "Graph RAG with Neo4j": "GraphRAG",
        "uv: Unified Python packaging": "uv",
        "Claude Code is now generally available": "Claude Code",
        "Python 3.13 released": "Python",
        # Perennials are a fallback: any other matching entry wins, however short its keyword.
        "Jev for Python developers": "Jev",
        "Jev Docker image": "Jev",
        "PQC in Python": "NIST post-quantum standards",
        "RAG for ChatGPT": "RAG",
        "Kubernetes MCP server": "MCP",
        "A JavaScript MCP server": "MCP",
        "Microsoft 365 Agents SDK": None,  # not OpenAI's
        "OpenAI Agents SDK is out": "OpenAI Agents SDK",
    }
    ids = {t: _story(db, run_id, str(i), t) for i, t in enumerate(titles)}
    db.commit()

    backtest.keyword_cluster(db, run_id, AS_OF, topics, lambda terms, before: 0)

    assert {t: _topic_of(db, i) for t, i in ids.items()} == titles


def test_keyword_prior_is_the_max_over_keywords_not_the_sum(db):
    run_id = start_run(db, AS_OF, "backtest")
    _story(db, run_id, "1", "Model Context Protocol servers everywhere")
    db.commit()
    counts = {"Model Context Protocol": 40, "MCP server": 25}

    backtest.keyword_cluster(db, run_id, AS_OF, ENTRIES[1:2],
                             lambda terms, before: sum(counts[t] for t in terms))

    assert db.execute("select prior_year_mentions from topics").fetchone()[
        "prior_year_mentions"] == 40


def _views_client(views, requests=None):
    def handler(request):
        if requests is not None:
            requests.append(request)
        items = [{"timestamp": f"{d:%Y%m%d}00", "views": v} for d, v in sorted(views.items())]
        return httpx.Response(200, json={"items": items})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_mainstream_date_is_first_5x_day():
    start, end = date(2024, 11, 20), date(2024, 11, 30)
    views = {start - timedelta(days=d): 200 for d in range(1, 61)}
    views[start - timedelta(days=30)] = 10_000   # one old spike doesn't move the median
    views.update({start: 900, start + timedelta(days=1): 1_000,  # 4.5x, then exactly 5x: not yet
                  start + timedelta(days=2): 1_001, start + timedelta(days=3): 9_000})
    del views[start - timedelta(days=5)]          # a missing day counts as 0 views
    requests = []

    found = backtest.mainstream_date(_views_client(views, requests), "Model Context Protocol",
                                     start, end)

    assert found == backtest.Mainstream(start + timedelta(days=2), None)
    (request,) = requests
    assert request.url.path == ("/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
                                "all-access/user/Model_Context_Protocol/daily/2024092100/2024113000")
    assert "skills-radar" in request.headers["User-Agent"]


def test_mainstream_date_needs_at_least_500_views():
    """With a prior median of 10, 5x is 50; the 500-view floor applies instead."""
    start, end = date(2024, 11, 20), date(2024, 11, 30)
    views = {start - timedelta(days=d): 10 for d in range(1, 61)}
    views.update({start: 300, start + timedelta(days=1): 500, start + timedelta(days=2): 501})

    found = backtest.mainstream_date(_views_client(views), "X", start, end)

    assert found == backtest.Mainstream(start + timedelta(days=2), None)


def test_mainstream_date_with_a_zero_median():
    """Views on only a few prior days: the median is 0, so only the floor counts."""
    start, end = date(2024, 11, 20), date(2024, 11, 30)
    views = {start - timedelta(days=d): 40 for d in range(1, 11)}
    views.update({start: 1, start + timedelta(days=1): 450, start + timedelta(days=4): 600})

    found = backtest.mainstream_date(_views_client(views), "X", start, end)

    assert found == backtest.Mainstream(start + timedelta(days=4), None)


def test_mainstream_date_flags_an_article_new_in_the_window():
    """No views at all in the 60 days before the search start: the date is unreliable."""
    start, end = date(2024, 11, 20), date(2024, 11, 30)
    views = {start + timedelta(days=1): 3, start + timedelta(days=2): 700}

    found = backtest.mainstream_date(_views_client(views), "X", start, end)

    assert found == backtest.Mainstream(start + timedelta(days=2), "article new")
    quiet = backtest.mainstream_date(_views_client({start: 3}), "X", start, end)
    assert quiet == backtest.Mainstream(None, "article new")


def test_mainstream_date_none_when_no_spike_or_no_article():
    start, end = date(2024, 11, 20), date(2024, 11, 22)
    flat = {start - timedelta(days=d): 5_000 for d in range(-2, 61)}
    assert backtest.mainstream_date(_views_client(flat), "Python", start, end) == \
        backtest.Mainstream(None, None)
    gone = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={})))
    assert backtest.mainstream_date(gone, "No such article", start, end) == \
        backtest.Mainstream(None, "no article")


def test_mainstream_date_encodes_slashes_and_spaces():
    seen = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200, json={"items": []})))
    backtest.mainstream_date(client, "AC/DC song", date(2024, 1, 1), date(2024, 1, 2))
    assert "/user/AC%2FDC_song/daily/" in str(seen[0].url)


def test_fill_mainstream_dates_searches_from_60_days_before_the_window(monkeypatch):
    asked = []

    def fake(client, article, start, end):
        asked.append((article, start))
        return backtest.Mainstream(start, "article new")

    monkeypatch.setattr(backtest, "mainstream_date", fake)
    topics = [{"name": "a", "mainstream_date": None, "wikipedia": "A"},
              {"name": "b", "mainstream_date": date(2024, 1, 1), "wikipedia": "B"},
              {"name": "c", "mainstream_date": None, "wikipedia": None}]

    out = backtest.fill_mainstream_dates(topics, None, date(2024, 11, 1))

    assert asked == [("A", date(2024, 9, 2))]
    assert [t["mainstream_date"] for t in out] == [date(2024, 9, 2), date(2024, 1, 1), None]
    assert out[0]["mainstream_reason"] == "article new"
    assert topics[0]["mainstream_date"] is None  # the input is not changed


# --- evaluate ------------------------------------------------------------------------------

def _scores(db, day, ranked, mode="backtest"):
    """A run for `day` whose topic_scores give `ranked` (topic names) falling priorities."""
    run_id = start_run(db, day, mode)
    for i, name in enumerate(ranked):
        tid = db.execute("select topic_id from topics where name = %s", (name,)).fetchone()
        if tid is None:
            tid = db.execute("insert into topics (name, canonical_name, kind, first_seen)"
                             " values (%s, lower(%s), 'course', %s) returning topic_id",
                             (name, name, day)).fetchone()
        db.execute("insert into topic_scores (run_id, topic_id, as_of, priority, stage, labels)"
                   " values (%s, %s, %s, %s, 'emerging', '{}')",
                   (run_id, tid["topic_id"], day, 1.0 - i / 100))
    db.commit()
    return run_id


LABELLED = [
    {"name": "MCP", "label": "positive", "keywords": ["MCP server"], "hype_date": D[1],
     "mainstream_date": D[4] + timedelta(days=20), "our_first_item": D[2] + timedelta(days=350)},
    {"name": "GraphRAG", "label": "positive", "keywords": ["GraphRAG"], "hype_date": D[0],
     "mainstream_date": D[3], "our_first_item": None},   # only reaches the top 2 on mainstream
    {"name": "Jev", "label": "positive", "keywords": ["Jev"], "hype_date": D[2],
     "mainstream_date": None, "our_first_item": D[4] + timedelta(days=100)},  # by alias
    {"name": "A2A", "label": "positive", "keywords": ["A2A"], "hype_date": D[3],
     "mainstream_date": None, "our_first_item": None},   # in window, never scored
    {"name": "Old", "label": "positive", "keywords": ["Old"], "hype_date": date(2020, 1, 1),
     "mainstream_date": None, "our_first_item": None},   # outside the window: not counted
    {"name": "RAG", "label": "positive", "keywords": ["RAG"], "hype_date": None,
     "mainstream_date": None, "our_first_item": None},   # undated: never in recall
    {"name": "DeepSeek R1", "label": "weak", "keywords": ["DeepSeek"], "hype_date": D[0]},
    {"name": "Rabbit R1", "label": "decoy", "keywords": ["Rabbit R1"], "hype_date": D[0]},
    {"name": "Python", "label": "perennial", "keywords": ["Python"], "hype_date": None},
    {"name": "Docker", "label": "perennial", "keywords": ["Docker"], "hype_date": None},
]


def test_evaluate_lead_and_recall(db):
    _scores(db, D[0], ["Rabbit R1", "DeepSeek R1", "Python", "x2"])
    _scores(db, D[1], ["x1", "DeepSeek R1", "Rabbit R1", "MCP", "Python"])
    _scores(db, D[2], ["MCP", "x1", "x2"])
    _scores(db, D[2], ["x1", "x2", "x3", "MCP"])            # a later re-run of D[2] wins
    _scores(db, D[3], ["GraphRAG", "DeepSeek R1", "TypeSafe tools", "RAG"])
    db.execute("update topics set aliases = '{TypeSafe Jev}' where name = 'TypeSafe tools'")
    db.commit()
    _scores(db, D[4], ["MCP", "TypeSafe tools", "x1"])
    _scores(db, D[4] - timedelta(days=30), ["Python"], mode="backfill")  # backfill: ignored

    m = backtest.evaluate(db, LABELLED, k=2)

    assert m["window"] == [D[0], D[4]] and m["days"] == 5 and m["k"] == 2
    assert m["scored_per_day"] == {D[0]: 4, D[1]: 5, D[2]: 4, D[3]: 4, D[4]: 3}
    assert m["positives_in_window"] == ["MCP", "GraphRAG", "Jev", "A2A"]
    # MCP: top 2 first on D[4] (the re-run demoted it on D[2]), 20 days before mainstream.
    # GraphRAG first reaches the top 2 on its mainstream day: a miss, lead 0.
    # Jev (by alias) reaches the top 2 on D[4] with no mainstream date: a hit without a bound,
    # left out of the lead vs mainstream but kept in the lead vs our first item (100 days).
    assert (m["recall_at_k"], m["recall_n"]) == (0.5, 4)
    assert m["hits_without_mainstream_bound"] == ["Jev"]
    assert (m["median_lead_days"], m["lead_n"]) == (10.0, 2)
    assert (m["median_lead_vs_ours"], m["lead_vs_ours_n"]) == (224.0, 2)  # MCP 348, Jev 100
    assert m["decoy_days_in_top_k"] == {"Rabbit R1": 1}
    assert m["perennial_days_in_top_k"] == {"Python": 0, "Docker": 0}
    # DeepSeek ranks above every in-window positive on D[0] (none listed) and D[1] (MCP 4th).
    assert (m["weak_days_above_positives"], m["weak_n"]) == (2, 5)
    assert m["jev_bar"] is True and m["jev_bar_days"] == [D[2], D[2] + timedelta(days=4)]
    rows = {r["name"]: r for r in m["per_topic"]}
    assert {k: rows["MCP"][k] for k in ("status", "first_top_k", "days_in_top_k", "best_rank",
                                        "days_listed", "hit", "lead_days", "lead_vs_ours")} == \
        {"status": "hit", "first_top_k": D[4], "days_in_top_k": 1, "best_rank": 1,
         "days_listed": 3, "hit": True, "lead_days": 20, "lead_vs_ours": 348}
    assert [rows[n]["status"] for n in ("GraphRAG", "Jev", "A2A", "Old", "RAG", "Python")] == [
        "miss", "hit (no mainstream bound)", "miss", "out of window", "undated (not in recall)",
        None]
    assert rows["Jev"]["best_rank"] == 2 and rows["Jev"]["lead_days"] is None
    assert rows["RAG"]["best_rank"] == 4 and rows["RAG"]["hit"] is None
    assert rows["Python"]["days_listed"] == 2 and rows["Python"]["best_rank"] == 3

    top = backtest.daily_top(db, n=2)
    assert [(r["as_of"], r["rank"], r["name"]) for r in top] == [
        (D[0], 1, "Rabbit R1"), (D[0], 2, "DeepSeek R1"), (D[1], 1, "x1"),
        (D[1], 2, "DeepSeek R1"), (D[2], 1, "x1"), (D[2], 2, "x2"), (D[3], 1, "GraphRAG"),
        (D[3], 2, "DeepSeek R1"), (D[4], 1, "MCP"), (D[4], 2, "TypeSafe tools")]


def test_evaluate_with_no_positives_in_window(db):
    _scores(db, D[0], ["x1", "DeepSeek R1"])
    m = backtest.evaluate(db, LABELLED[4:], k=5)
    assert (m["recall_at_k"], m["recall_n"]) == (None, 0)
    assert m["median_lead_days"] is None and m["median_lead_vs_ours"] is None
    assert m["weak_days_above_positives"] is None and m["jev_bar"] is None


def test_jev_bar_uses_the_five_days_from_early_access(db):
    jev = [{"name": "Jev", "label": "positive", "keywords": ["Jev"],
            "hype_date": date(2026, 9, 15), "mainstream_date": None, "our_first_item": None}]
    for day in (date(2026, 9, 14), date(2026, 9, 20)):
        _scores(db, day, ["Jev"])
    late = backtest.evaluate(db, jev)
    assert late["jev_bar"] is False
    assert late["jev_bar_days"] == [date(2026, 9, 15), date(2026, 9, 19)]
    _scores(db, date(2026, 9, 19), ["Jev"])
    assert backtest.evaluate(db, jev)["jev_bar"] is True


def _item(db, run_id, ext, title, created, author, comments=()):
    save_items(db, run_id, [RawItem(source="hn", external_id=ext, url=f"https://e.com/{ext}",
                                    title=title, text="", created_at=datetime.combine(
                                        created, time(12), UTC),
                                    metrics={"points": 999}, author_hash=author)])
    save_activity(db, [("hn", ext, day, n) for day, n in comments])


def test_why_missed_counts_matched_items_candidates_authors_and_comments(db, tmp_path):
    for day in D[:3]:
        _scores(db, day, ["x1"])
    run_id = start_run(db, D[0], "backtest")
    _item(db, run_id, "g1", "GraphRAG intro", D[0], "a1", [(D[0], 5), (D[1], 10)])
    _item(db, run_id, "g2", "Why GraphRAG", D[1], "a2", [(D[1], 12)])
    _item(db, run_id, "g3", "graphrag again", D[1], "a2", [(D[2], 20)])
    _item(db, run_id, "g4", "GraphRAG later", D[3], "a4", [(D[3], 50)])  # after the window
    _item(db, run_id, "d1", "DeepSeek R1 is out", D[2], "a3")
    _item(db, run_id, "o1", "A pelican on a bicycle", D[1], "a5", [(D[1], 99)])
    db.commit()
    entries = [
        {"name": "GraphRAG", "label": "positive", "keywords": ["GraphRAG"], "hype_date": D[1],
         "mainstream_date": None, "our_first_item": None},
        {"name": "RAG", "label": "positive", "keywords": ["RAG"], "hype_date": None},  # undated
        {"name": "Old", "label": "positive", "keywords": ["Old"], "hype_date": D[4] + timedelta(days=4)},
        {"name": "DeepSeek R1", "label": "weak", "keywords": ["DeepSeek"], "hype_date": None},
        {"name": "Python", "label": "perennial", "keywords": ["Python"], "hype_date": None},
    ]

    m = backtest.evaluate(db, entries)

    # Points are ignored (backtest): only >= 10 comments by the day makes a candidate.
    assert m["why_missed"] == [
        {"name": "GraphRAG", "label": "positive",
         "cells": {D[0]: (1, 0, 0, 5), D[1]: (3, 2, 2, 27), D[2]: (3, 3, 2, 47)}},
        {"name": "DeepSeek R1", "label": "weak",
         "cells": {D[0]: (0, 0, 0, 0), D[1]: (0, 0, 0, 0), D[2]: (1, 0, 0, 0)}},
    ]
    path = tmp_path / "r.md"
    backtest.write_report(m, [], path)
    text = path.read_text()
    assert "## Why missed" in text and "m = keyword-matched HN items created in days 0-2" in text
    assert f"| topic | label | {D[0]:%m-%d} | {D[1]:%m-%d} | {D[2]:%m-%d} |" in text
    assert "| GraphRAG | positive | 1/0/0/5 | 3/2/2/27 | 3/3/2/47 |" in text
    assert "| DeepSeek R1 | weak | 0/0/0/0 | 0/0/0/0 | 1/0/0/0 |" in text


# --- report --------------------------------------------------------------------------------

CAVEAT = ("Keyword mode ranks only the labelled topics; the proof is an --llm run on a window "
          "after the model's training cutoff.")


def _row(day, rank, name, stage):
    return {"as_of": day, "rank": rank, "name": name, "priority": 0.5, "n": 1.0, "u": 0.5,
            "r": 1.0, "t": 1.0, "stage": stage, "labels": ["framework_tool"], "coverage": "none"}


def test_report_has_counts_n_caveat_and_coverage_note(db, tmp_path):
    _scores(db, D[0], ["MCP", "Rabbit R1"])
    labelled = [{**LABELLED[0], "mainstream_reason": "article new"}, *LABELLED[1:]]
    metrics = backtest.evaluate(db, labelled, k=5)
    top = [_row(D[0], 1, "MCP", "saturated"), _row(D[0], 2, "Rabbit R1", "saturated"),
           _row(D[0], 3, "x", "sweet spot"), _row(D[1], 1, "MCP", "emerging")]
    path = tmp_path / "sub" / "report.md"

    backtest.write_report(metrics, top, path, keyword_mode=True,
                          context={"schema": "bt_x", "clustering": "keyword"})

    text = path.read_text()
    assert "Catalog coverage not checked" in text
    assert "- schema: bt_x" in text
    assert "| day | topics scored | sweet spot | emerging | too early | saturated |" in text
    assert f"| {D[0]} | 2 | 1 | 0 | 0 | 2 |" in text
    assert f"| {D[1]} | – | 0 | 1 | 0 | 0 |" in text
    # Only GraphRAG's hype date is in the one-day window, and it is not listed.
    assert "| recall@5 | 0.000 | 1 |" in text
    bar = text.index("## Pass bar")
    assert bar < text.index(CAVEAT) < text.index("| check | value | n | result |")
    assert "| recall@5 >= 60% | 0.000 | 1 | FAIL |" in text
    assert "| weak days ranked above every positive (target 0) | 0 | 1 | PASS |" in text
    assert "Jev in top" not in text  # Jev is not in this window
    assert "| GraphRAG | positive | miss |" in text
    assert "| RAG | positive | undated (not in recall) |" in text
    assert f"{D[4] + timedelta(days=20)} (unreliable: article new)" in text
    assert "| 1 | MCP | 0.500 |" in text

    metrics |= {"jev_bar": False, "jev_bar_days": [date(2026, 9, 15), date(2026, 9, 19)]}
    backtest.write_report(metrics, top, path, catalog=["curator", "curator"])
    text = path.read_text()
    assert "Catalog coverage not checked" not in text and CAVEAT not in text
    assert "> **Catalog: curator**" in text
    assert "| Jev in top 5 on any day 2026-09-15..2026-09-19 | – | – | FAIL |" in text


def _breakdown_scores(db, day, source, snapshot=None, undated=None):
    run_id = _scores(db, day, [f"t{day}"])
    breakdown = {"catalog_source": source, "catalog_snapshot": snapshot}
    if undated:
        breakdown["catalog_undated"] = undated
    db.execute("update topic_scores set breakdown = %s where run_id = %s",
               (Jsonb(breakdown), run_id))
    db.commit()


def test_catalog_days_reads_each_days_latest_run(db):
    _breakdown_scores(db, D[0], "csv", "2026-04-02")
    _breakdown_scores(db, D[1], None)
    _breakdown_scores(db, D[1], "curator")  # a re-run of the day replaces the earlier one
    _breakdown_scores(db, D[2], None)
    _breakdown_scores(db, D[3], "curator", undated=2)
    start_run(db, D[4], "backtest")  # a day with nothing scored is not counted

    assert backtest.catalog_days(db) == ["csv snapshot 2026-04-02", "curator", None,
                                         "curator (2 items without a release date)"]


def test_report_names_the_catalog_and_days_not_checked(db, tmp_path):
    metrics = backtest.evaluate(db, LABELLED)
    path = tmp_path / "r.md"

    backtest.write_report(metrics, [], path,
                          catalog=["csv snapshot 2026-04-02", None, "csv snapshot 2026-04-02"])

    text = path.read_text()
    assert "Catalog coverage not checked" not in text
    assert "> **Catalog: csv snapshot 2026-04-02**" in text
    assert "not checked on 1 of 3 scored days" in text
    assert "2020-11-19" in text  # says how undated items are treated
    assert "reflects today's catalog" not in text
    for unchecked in (None, [], [None, None]):
        backtest.write_report(metrics, [], path, catalog=unchecked)
        assert "Catalog coverage not checked" in path.read_text()


def test_report_says_todays_catalog_when_items_had_no_date(db, tmp_path):
    path = tmp_path / "r.md"
    backtest.write_report(backtest.evaluate(db, LABELLED), [], path,
                          catalog=["curator", "curator (2 items without a release date)"])
    text = path.read_text()
    assert "> **Catalog: curator, curator (2 items without a release date)**" in text
    assert "coverage reflects today's catalog" in text
    assert "ignored on that day" not in text


# --- aggregate over windows ----------------------------------------------------------------

E0 = D[0] + timedelta(days=100)
WINDOW_TOPICS = [
    {"name": "MCP", "label": "positive", "keywords": ["MCP"], "hype_date": D[0],
     "mainstream_date": D[0] + timedelta(days=30), "our_first_item": D[0] + timedelta(days=100)},
    {"name": "GraphRAG", "label": "positive", "keywords": ["GraphRAG"], "hype_date": E0,
     "mainstream_date": E0 + timedelta(days=10), "our_first_item": None},
    {"name": "RAG", "label": "positive", "keywords": ["RAG"], "hype_date": None,
     "mainstream_date": None, "our_first_item": None},
    {"name": "DeepSeek R1", "label": "weak", "keywords": ["DeepSeek"], "hype_date": None},
    {"name": "Rabbit R1", "label": "decoy", "keywords": ["Rabbit R1"], "hype_date": None},
    {"name": "Python", "label": "perennial", "keywords": ["Python"], "hype_date": None},
]


def _two_windows(db):
    """Metrics of two replays evaluated one after the other in the same schema."""
    _scores(db, D[0], ["MCP", "Python"])
    _scores(db, D[1], ["Rabbit R1", "RAG"])
    first = backtest.evaluate(db, WINDOW_TOPICS, k=2)
    db.execute("delete from topic_scores")
    db.execute("delete from runs")
    db.commit()
    _scores(db, E0, ["GraphRAG", "DeepSeek R1"])
    _scores(db, E0 + timedelta(days=1), ["x1", "Python", "MCP"])
    second = backtest.evaluate(db, WINDOW_TOPICS, k=2)
    return [{"name": "w1", "start": D[0], "end": D[1], "schema": "bt_w1", "metrics": first},
            {"name": "w2", "start": E0, "end": E0 + timedelta(days=1), "schema": "bt_w2",
             "metrics": second}]


def test_lead_rows_flag_unreliable_mainstream_dates(db, tmp_path):
    """Lead rows show how many mainstream dates carry the "article new" flag."""
    entries = [
        {"name": "MCP", "label": "positive", "keywords": ["MCP"], "hype_date": D[0],
         "mainstream_date": D[0] + timedelta(days=20), "mainstream_reason": "article new",
         "our_first_item": None},
        {"name": "GraphRAG", "label": "positive", "keywords": ["GraphRAG"], "hype_date": D[0],
         "mainstream_date": D[0] + timedelta(days=5), "mainstream_reason": None,
         "our_first_item": None},
    ]
    _scores(db, D[0], ["MCP", "GraphRAG"])
    m = backtest.evaluate(db, entries)
    assert (m["median_lead_days"], m["lead_n"], m["lead_unreliable"]) == (12.5, 2, 1)
    results = [{"name": "w1", "start": D[0], "end": D[0], "schema": "bt_w1", "metrics": m}]
    agg = backtest.aggregate(results)
    assert (agg["lead_n"], agg["lead_unreliable"]) == (2, 1)

    one, pooled = tmp_path / "one.md", tmp_path / "all.md"
    backtest.write_report(m, [], one)
    backtest.write_aggregate_report(agg, results, pooled)

    for path in (one, pooled):
        text = path.read_text()
        assert "| median lead vs mainstream (days) | 12.500 | 2 (1 unreliable) |" in text
        assert "| median lead >= 14 days before mainstream | 12.500 | 2 (1 unreliable) | FAIL |" \
            in text


def test_aggregate_pools_windows(db, tmp_path):
    results = _two_windows(db)

    agg = backtest.aggregate(results)

    assert (agg["recall_at_k"], agg["recall_n"]) == (1.0, 2)
    assert (agg["median_lead_days"], agg["lead_n"]) == (20.0, 2)       # MCP 30, GraphRAG 10
    assert (agg["median_lead_vs_ours"], agg["lead_vs_ours_n"]) == (100.0, 1)
    assert agg["decoy_days_in_top_k"] == {"Rabbit R1": 1}
    assert agg["perennial_days_in_top_k"] == {"Python": 2}
    assert (agg["weak_days_above_positives"], agg["weak_n"]) == (0, 4)
    assert agg["jev_bar"] is None
    assert agg["undated"] == {"RAG": {"w1": 2, "w2": None}}

    path = tmp_path / "all.md"
    backtest.write_aggregate_report(agg, results, path, keyword_mode=True)
    text = path.read_text()
    assert "Catalog coverage not checked" in text and CAVEAT in text
    assert agg["catalog"] == []  # neither window's metrics name a catalog
    assert "| recall@2 | 1.000 | 2 |" in text
    assert "| recall@2 >= 60% | 1.000 | 2 | PASS |" in text
    assert "| undated positive (not in recall) | w1 | w2 |" in text
    assert "| RAG | 2 | – |" in text
    assert f"| w1 | {D[0]}..{D[1]} | bt_w1 | 2 | 1 | 1.000 | 2..2 |" in text
    assert f"| w2 | GraphRAG | hit | {E0} |" in text


def test_run_all_replays_each_window_in_its_own_schema(db, tmp_path, monkeypatch, capsys):
    results = _two_windows(db)
    windows = tmp_path / "windows.yaml"
    windows.write_text(yaml.safe_dump([{k: r[k] for k in ("name", "start", "end")}
                                       for r in results]))
    results[0]["metrics"]["catalog"] = ["csv snapshot 2026-04-02", None]
    results[1]["metrics"]["catalog"] = ["csv snapshot 2026-04-02"] * 2
    calls = []

    def fake(start, end, schema=None, keyword=True, topics_path=None, url=None):
        calls.append((start, end, schema, keyword))
        return next(r["metrics"] for r in results if r["schema"] == schema)

    monkeypatch.setattr(backtest, "run_backtest", fake)
    report = tmp_path / "report_all.md"

    agg = backtest.run_all(windows, keyword=False, report_path=report)

    assert calls == [(D[0], D[1], "bt_w1", False), (E0, E0 + timedelta(days=1), "bt_w2", False)]
    text = report.read_text()
    assert agg["recall_n"] == 2 and "| w2 |" in text
    assert "> **Catalog: csv snapshot 2026-04-02**" in text
    assert "not checked on 1 of 4 scored days" in text
    assert capsys.readouterr().err.count("knows how") == 2  # both windows end before 2026-07


def test_run_all_can_rerun_a_subset_of_windows(db, tmp_path, monkeypatch):
    results = _two_windows(db)
    windows = tmp_path / "windows.yaml"
    windows.write_text(yaml.safe_dump([{k: r[k] for k in ("name", "start", "end")}
                                       for r in results]))
    calls = []

    def fake(start, end, schema=None, keyword=True, topics_path=None, url=None):
        calls.append(schema)
        return next(r["metrics"] for r in results if r["schema"] == schema)

    monkeypatch.setattr(backtest, "run_backtest", fake)

    agg = backtest.run_all(windows, names=["w2"], report_path=tmp_path / "r.md")

    assert calls == ["bt_w2"] and agg["recall_n"] == 1
    with pytest.raises(ValueError, match="nope"):
        backtest.run_all(windows, names=["w2", "nope"], report_path=tmp_path / "r.md")
    assert calls == ["bt_w2"]  # nothing replayed when a name is unknown


def test_windows_yaml_has_one_window_per_dated_positive():
    topics = backtest.load_topics(REPO / "backtest" / "topics.yaml")
    windows = backtest.load_topics(REPO / "backtest" / "windows.yaml")
    dated = {t["name"]: t["hype_date"] for t in topics
             if t["label"] == "positive" and t["hype_date"]}

    by_topic = {w["topic"]: w for w in windows}
    assert len(by_topic) == len(windows) and set(by_topic) == set(dated)
    for name, hype in dated.items():
        w = by_topic[name]
        assert backtest.re.fullmatch(r"[a-z0-9_]+", w["name"])
        if name == "Jev":
            assert (w["start"], w["end"]) == (date(2026, 9, 8), date(2026, 9, 22))
        else:
            assert (w["start"], w["end"]) == (hype - timedelta(days=14), hype + timedelta(days=7))


# --- replay --------------------------------------------------------------------------------

def _empty(request):
    if request.url.host == "api.github.com":
        return httpx.Response(200, json=[])
    return httpx.Response(200, json={"hits": [], "nbHits": 0})


@pytest.fixture
def schema(db_url):
    name = f"bt_test_{uuid.uuid4().hex[:8]}"
    yield name
    con = psycopg.connect(db_url)
    con.execute(f'drop schema if exists "{name}" cascade')
    con.commit()
    con.close()


def test_replay_recreates_schema_backfills_then_runs_each_day(db_url, schema, tmp_path,
                                                              monkeypatch):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")
    monkeypatch.setattr(cluster_mod, "ask_json", lambda *a, **k: pytest.fail("LLM called"))
    old = connect(db_url, schema)
    old.execute("create table leftover (x int)")
    old.commit()
    old.close()
    topics = tmp_path / "topics.yaml"
    topics.write_text(yaml.safe_dump(ENTRIES))
    hosts = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: hosts.append(r.url.host) or _empty(r)))

    backtest.replay(D[0], D[2], schema, topics, client=client, url=db_url, backfill_days=2)

    # Replays collect Hacker News only: no advisories (backtests score course topics) and no
    # GitHub repos (no star history), though both are enabled for live runs.
    assert {"ghsa", "github"} <= set(enabled_sources())
    assert "api.github.com" not in hosts and "hn.algolia.com" in hosts

    con = connect(db_url, schema)
    try:
        tables = {r["table_name"] for r in con.execute(
            "select table_name from information_schema.tables where table_schema = %s",
            (schema,))}
        assert "leftover" not in tables and {"runs", "topic_scores"} <= tables
        runs = con.execute("select mode, as_of from runs order by run_id").fetchall()
        assert [(r["mode"], r["as_of"]) for r in runs] == [
            ("backfill", D[0] - timedelta(days=1)),
            ("backtest", D[0]), ("backtest", D[1]), ("backtest", D[2])]
        assert {s for r in con.execute("select sources_done from runs")
                for s in r["sources_done"]} == {"hn"}
    finally:
        con.close()


def test_replay_refuses_schemas_without_bt_prefix(tmp_path):
    with pytest.raises(ValueError, match="bt_"):
        backtest.replay(D[0], D[1], "public", tmp_path / "t.yaml")


# --- topics.yaml -----------------------------------------------------------------------------

SPEC_TOPICS = {
    "positive": {"RAG", "LangGraph / agentic AI", "CrewAI", "LLM fine-tuning", "MCP", "A2A",
                 "OpenAI Agents SDK", "GraphRAG", "NIST post-quantum standards", "uv",
                 "Claude Code", "Jev"},
    "weak": {"DeepSeek R1", "vibe coding"},
    "decoy": {"Reflection 70B", "Rabbit R1", "CrowdStrike outage", "xz backdoor"},
    "perennial": {"Python", "Kubernetes", "ChatGPT", "JavaScript", "Docker"},
}


def test_topics_yaml_has_every_spec_topic_with_safe_keywords():
    topics = backtest.load_topics(REPO / "backtest" / "topics.yaml")

    by_label = {}
    for t in topics:
        assert {"name", "label", "keywords", "hype_date", "mainstream_date", "our_first_item",
                "wikipedia"} <= set(t), t["name"]
        assert t["keywords"] and t.get("type") in (None, *cluster_mod.TOPIC_TYPES)
        by_label.setdefault(t["label"], set()).add(t["name"])
        if t["hype_date"] is not None:
            assert t["hype_date_source"] == "spec"
    assert by_label == SPEC_TOPICS
    # keyword_cluster creates topics with create_or_merge: no two entries may merge.
    known = []
    for i, t in enumerate(topics):
        assert match_topic(t["name"], known, load_aliases()) is None, t["name"]
        known.append({"topic_id": i, "canonical_name": canonical(t["name"], load_aliases()),
                      "aliases": []})
    match = {t["name"]: backtest.matcher(t["keywords"]) for t in topics}
    assert match["uv"].search("uv: Python packaging in Rust")
    assert not match["uv"].search("uvicorn and uvloop: fast ASGI")
    assert not match["uv"].search("UV index forecast for Toronto")
    assert match["MCP"].search("Show HN: an MCP server for Postgres")
    assert not match["MCP"].search("MCP-1 protein study")
    agents = match["OpenAI Agents SDK"]
    assert agents.search("OpenAI Agents SDK") and agents.search("pip install openai-agents")
    assert not agents.search("Microsoft 365 Agents SDK")
    assert not any(k.lower() == "agents sdk"
                   for t in topics for k in t["keywords"])  # never bare


# --- CLI -------------------------------------------------------------------------------------

@pytest.fixture
def cli_calls(monkeypatch):
    calls = []
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret
    monkeypatch.setattr(cli.backtest, "run_backtest",
                        lambda start, end, schema=None, keyword=True: calls.append(
                            ("one", start, end, schema, keyword)) or {})
    monkeypatch.setattr(cli.backtest, "run_all",
                        lambda keyword=True, names=None: calls.append(
                            ("all", keyword, names)) or {})
    return calls


def test_cli_backtest(cli_calls, capsys):
    cli.main(["backtest", "--from", "2024-11-01", "--to", "2024-12-15"])
    assert "knows how" not in capsys.readouterr().err  # keyword mode: no warning
    cli.main(["backtest", "--from", "2026-09-08", "--to", "2026-09-22", "--schema", "bt_jev",
              "--llm"])
    assert "knows how" not in capsys.readouterr().err  # after the model's training cutoff
    cli.main(["backtest", "--from", "2024-11-01", "--to", "2024-12-15", "--llm"])
    assert "knows how" in capsys.readouterr().err
    cli.main(["backtest", "--all"])
    cli.main(["backtest", "--all", "--llm"])
    cli.main(["backtest", "--all", "--windows", "graphrag,mcp"])

    assert cli_calls == [("one", date(2024, 11, 1), date(2024, 12, 15), None, True),
                         ("one", date(2026, 9, 8), date(2026, 9, 22), "bt_jev", False),
                         ("one", date(2024, 11, 1), date(2024, 12, 15), None, False),
                         ("all", True, None), ("all", False, None),
                         ("all", True, ["graphrag", "mcp"])]


@pytest.mark.parametrize("argv", [["backtest"], ["backtest", "--from", "2024-11-01"],
                                  ["backtest", "--all", "--from", "2024-11-01"],
                                  ["backtest", "--all", "--schema", "bt_x"],
                                  ["backtest", "--from", "2024-11-01", "--to", "2024-11-02",
                                   "--windows", "mcp"]])
def test_cli_backtest_needs_a_window_or_all(cli_calls, argv):
    with pytest.raises(SystemExit):
        cli.main(argv)
    assert cli_calls == []


def test_keyword_cluster_binds_like_cluster(db):
    """`partial(keyword_cluster, topics=..., prior_fn=...)` is a valid pipeline cluster_fn."""
    fn = partial(backtest.keyword_cluster, topics=ENTRIES, prior_fn=lambda t, d: 0)
    run_id = start_run(db, AS_OF, "backtest")
    assert fn(db, run_id, AS_OF) == {"assigned": 0, "created": 0, "dropped": 0, "unassigned": 0}
