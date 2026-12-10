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

from radar.common.db import connect
from radar.scout import backtest, cli
from radar.scout import cluster as cluster_mod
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
        "UV": _story(db, run_id, "2", "UV: an extremely fast Python package manager"),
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
        "UV": "uv",          # case-insensitive; the first matching entry wins over Python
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
    assert sorted(priors) == [(["Model Context Protocol", "MCP server"], AS_OF), (["uv"], AS_OF)]

    # A later day reuses the topics and only takes new candidates.
    later = _story(db, run_id, "8", "uv 0.5 is out", day=AS_OF + timedelta(days=1))
    db.commit()
    out = backtest.keyword_cluster(db, run_id, AS_OF + timedelta(days=1), ENTRIES, prior_fn)
    assert out == {"assigned": 1, "created": 0, "dropped": 0, "unassigned": 0}
    assert _topic_of(db, later) == "uv" and len(priors) == 2


def test_mainstream_date_is_first_5x_day():
    start, end = date(2024, 11, 20), date(2024, 11, 30)
    views = {start - timedelta(days=d): 100 for d in range(1, 61)}
    views[start - timedelta(days=30)] = 10_000   # one old spike doesn't move the median
    views.update({start: 400, start + timedelta(days=1): 500,   # 4x, then exactly 5x: not yet
                  start + timedelta(days=2): 501, start + timedelta(days=3): 9_000})
    del views[start - timedelta(days=5)]          # a missing day counts as 0 views
    requests = []

    def handler(request):
        requests.append(request)
        items = [{"timestamp": f"{d:%Y%m%d}00", "views": v} for d, v in sorted(views.items())]
        return httpx.Response(200, json={"items": items})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert backtest.mainstream_date(client, "Model Context Protocol", start, end) == \
        start + timedelta(days=2)
    (request,) = requests
    assert request.url.path == ("/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
                                "all-access/user/Model_Context_Protocol/daily/2024092100/2024113000")
    assert "skills-radar" in request.headers["User-Agent"]


def test_mainstream_date_none_when_no_spike_or_no_article():
    start, end = date(2024, 11, 20), date(2024, 11, 22)
    flat = {"items": [{"timestamp": f"{start - timedelta(days=d):%Y%m%d}00", "views": 50}
                      for d in range(-2, 61)]}
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=flat)))
    assert backtest.mainstream_date(client, "Python (programming language)", start, end) is None
    gone = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={})))
    assert backtest.mainstream_date(gone, "No such article", start, end) is None


def test_mainstream_date_encodes_slashes_and_spaces():
    seen = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200, json={"items": []})))
    backtest.mainstream_date(client, "AC/DC song", date(2024, 1, 1), date(2024, 1, 2))
    assert "/user/AC%2FDC_song/daily/" in str(seen[0].url)


def test_fill_mainstream_dates_only_fills_missing_dates_with_an_article(monkeypatch):
    asked = []
    monkeypatch.setattr(backtest, "mainstream_date",
                        lambda client, article, start, end: asked.append(article) or start)
    topics = [{"name": "a", "mainstream_date": None, "wikipedia": "A"},
              {"name": "b", "mainstream_date": date(2024, 1, 1), "wikipedia": "B"},
              {"name": "c", "mainstream_date": None, "wikipedia": None}]

    out = backtest.fill_mainstream_dates(topics, None, date(2024, 11, 1))

    assert asked == ["A"]
    assert [t["mainstream_date"] for t in out] == [date(2024, 11, 1), date(2024, 1, 1), None]
    assert out[0]["mainstream_source"] == "wikimedia" and topics[0]["mainstream_date"] is None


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
     "mainstream_date": D[3], "our_first_item": None},   # only reaches the top 2 after mainstream
    {"name": "Jev", "label": "positive", "keywords": ["Jev"], "hype_date": D[2],
     "mainstream_date": None, "our_first_item": None},   # matched by alias, not by name
    {"name": "A2A", "label": "positive", "keywords": ["A2A"], "hype_date": D[3],
     "mainstream_date": None, "our_first_item": None},   # in window, never scored
    {"name": "Old", "label": "positive", "keywords": ["Old"], "hype_date": date(2020, 1, 1),
     "mainstream_date": None, "our_first_item": None},   # outside the window: not counted
    {"name": "Rabbit R1", "label": "decoy", "keywords": ["Rabbit R1"], "hype_date": D[0]},
    {"name": "Python", "label": "perennial", "keywords": ["Python"], "hype_date": None},
    {"name": "Docker", "label": "perennial", "keywords": ["Docker"], "hype_date": None},
]


def test_evaluate_lead_and_recall(db):
    _scores(db, D[0], ["Rabbit R1", "x1", "Python", "x2"])
    _scores(db, D[1], ["x1", "Rabbit R1", "x2", "Python"])
    _scores(db, D[2], ["MCP", "x1", "x2"])
    _scores(db, D[2], ["x1", "x2", "x3", "MCP"])            # a later re-run of D[2] wins
    _scores(db, D[3], ["GraphRAG", "x1", "TypeSafe tools"])
    db.execute("update topics set aliases = '{TypeSafe Jev}' where name = 'TypeSafe tools'")
    db.commit()
    _scores(db, D[4], ["MCP", "x1"])
    _scores(db, D[4] - timedelta(days=30), ["Python"], mode="backfill")  # backfill: ignored

    m = backtest.evaluate(db, LABELLED, k=2)

    assert m["window"] == [D[0], D[4]] and m["days"] == 5 and m["k"] == 2
    assert m["positives_in_window"] == ["MCP", "GraphRAG", "Jev", "A2A"]
    # MCP is top 2 first on D[4] (the re-run demoted it on D[2]): hit, 20 days before mainstream.
    # GraphRAG first reaches the top 2 on its mainstream day: a miss, lead 0.
    # Jev ranks 3rd (by alias) on D[3]: listed, never top 2, so a miss. A2A never listed.
    assert m["recall_at_k"] == 0.25
    assert m["median_lead_days"] == 10.0          # median of MCP 20 and GraphRAG 0
    assert m["median_lead_vs_ours"] == 348.0      # MCP only: (D[2] + 350) - D[4]
    assert m["decoy_days_in_top_k"] == {"Rabbit R1": 2}
    assert m["perennial_days_in_top_k"] == {"Python": 0, "Docker": 0}
    rows = {r["name"]: r for r in m["per_topic"]}
    assert {k: rows["MCP"][k] for k in ("first_top_k", "days_in_top_k", "best_rank",
                                        "days_listed", "hit", "lead_days", "lead_vs_ours")} == \
        {"first_top_k": D[4], "days_in_top_k": 1, "best_rank": 1, "days_listed": 2,
         "hit": True, "lead_days": 20, "lead_vs_ours": 348}
    assert rows["Jev"]["best_rank"] == 3 and rows["Jev"]["hit"] is False
    assert rows["A2A"]["days_listed"] == 0 and rows["A2A"]["first_top_k"] is None
    assert rows["Old"]["in_window"] is False and rows["Old"]["hit"] is None
    assert rows["Python"]["days_listed"] == 2 and rows["Python"]["best_rank"] == 3

    top = backtest.daily_top(db, n=2)
    assert [(r["as_of"], r["rank"], r["name"]) for r in top] == [
        (D[0], 1, "Rabbit R1"), (D[0], 2, "x1"), (D[1], 1, "x1"), (D[1], 2, "Rabbit R1"),
        (D[2], 1, "x1"), (D[2], 2, "x2"), (D[3], 1, "GraphRAG"), (D[3], 2, "x1"),
        (D[4], 1, "MCP"), (D[4], 2, "x1")]


def test_evaluate_with_no_positives_in_window(db):
    _scores(db, D[0], ["x1"])
    m = backtest.evaluate(db, LABELLED[4:], k=5)
    assert m["recall_at_k"] is None and m["median_lead_days"] is None
    assert m["median_lead_vs_ours"] is None


# --- report --------------------------------------------------------------------------------

def _row(day, rank, name, stage):
    return {"as_of": day, "rank": rank, "name": name, "priority": 0.5, "n": 1.0, "u": 0.5,
            "r": 1.0, "t": 1.0, "stage": stage, "labels": ["framework_tool"], "coverage": "none"}


def test_report_has_stage_counts_and_coverage_note(db, tmp_path):
    _scores(db, D[0], ["MCP", "Rabbit R1"])
    metrics = backtest.evaluate(db, LABELLED, k=5)
    top = [_row(D[0], 1, "MCP", "saturated"), _row(D[0], 2, "Rabbit R1", "saturated"),
           _row(D[0], 3, "x", "sweet spot"), _row(D[1], 1, "MCP", "emerging")]
    path = tmp_path / "sub" / "report.md"

    backtest.write_report(metrics, top, path, context={"schema": "bt_x", "clustering": "keyword"})

    text = path.read_text()
    assert "Catalog coverage not checked" in text
    assert "- schema: bt_x" in text
    assert "| day | sweet spot | emerging | too early | saturated |" in text
    assert f"| {D[0]} | 1 | 0 | 0 | 2 |" in text
    assert f"| {D[1]} | 0 | 1 | 0 | 0 |" in text
    assert "| recall@5 |" in text and "| MCP | positive |" in text
    assert "| 1 | MCP | 0.500 |" in text

    backtest.write_report(metrics, top, path, coverage_checked=True)
    assert "Catalog coverage not checked" not in path.read_text()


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
    client = httpx.Client(transport=httpx.MockTransport(_empty))

    backtest.replay(D[0], D[2], schema, topics, client=client, url=db_url, backfill_days=2)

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
    match ={t["name"]: backtest.matcher(t["keywords"]) for t in topics}
    assert match["uv"].search("uv: Python packaging in Rust")
    assert not match["uv"].search("uvicorn and uvloop: fast ASGI")
    assert not match["uv"].search("UV index forecast for Toronto")
    assert match["MCP"].search("Show HN: an MCP server for Postgres")
    assert not match["MCP"].search("MCP-1 protein study")


# --- CLI -------------------------------------------------------------------------------------

def test_cli_backtest(monkeypatch):
    calls = []
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret
    monkeypatch.setattr(cli.backtest, "run_backtest",
                        lambda start, end, schema=None, keyword=True: calls.append(
                            (start, end, schema, keyword)) or {})

    cli.main(["backtest", "--from", "2024-11-01", "--to", "2024-12-15"])
    cli.main(["backtest", "--from", "2026-09-08", "--to", "2026-09-22", "--schema", "bt_jev",
              "--llm"])

    assert calls == [(date(2024, 11, 1), date(2024, 12, 15), None, True),
                     (date(2026, 9, 8), date(2026, 9, 22), "bt_jev", False)]


def test_keyword_cluster_binds_like_cluster(db):
    """`partial(keyword_cluster, topics=..., prior_fn=...)` is a valid pipeline cluster_fn."""
    fn = partial(backtest.keyword_cluster, topics=ENTRIES, prior_fn=lambda t, d: 0)
    run_id = start_run(db, AS_OF, "backtest")
    assert fn(db, run_id, AS_OF) == {"assigned": 0, "created": 0, "dropped": 0, "unassigned": 0}
