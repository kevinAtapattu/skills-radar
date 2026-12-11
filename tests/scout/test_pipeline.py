"""The in-process pipeline (`pipeline.run`, `pipeline.backfill`) and the `radar-scout` CLI.

HN, GHSA and GitHub search answers come from the recorded fixtures in tests/fixtures/ (see
.superpowers/sdd/2026-12-10-topic-scout/fixtures/README.md and tests/scout/test_github.py);
the LLM is stubbed.
"""
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from radar.scout import brief as brief_mod
from radar.scout import cli, pipeline
from radar.scout import cluster as cluster_mod
from radar.scout.catalog import CatalogError, CatalogItem

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
AS_OF = date(2025, 12, 10)  # the stories in hn/stories_page.json were posted that day
HOT = {"46225803", "46225712"}  # given >= 20 points below, so live runs cluster them


def load(name):
    return json.loads((FIXTURES / name).read_text())


def stories():
    page = load("hn/stories_page.json")
    for hit in page["hits"]:
        if hit["objectID"] in HOT:
            hit["points"] = max(hit["points"], 30)
    return page


NO_REPOS = {"total_count": 0, "incomplete_results": False, "items": []}


def respond(request):
    if request.url.path == "/search/repositories":  # repos created 2025-12-09, >= 50 stars
        return httpx.Response(200, json=load("github/search_page.json"))
    if request.url.host == "api.github.com":
        return httpx.Response(200, json=load("ghsa/page1.json"))  # no Link header: one page
    if request.url.path.endswith("/search"):  # prior_mentions
        return httpx.Response(200, json=load("hn/prior_mentions.json"))
    if request.url.params["tags"] == "comment":
        return httpx.Response(200, json=load("hn/comments_page.json"))
    return httpx.Response(200, json=stories())


def mock_client(handler=respond):
    requests = []

    def record(request):
        requests.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(record)), requests


def empty(request):
    if request.url.path == "/search/repositories":
        return httpx.Response(200, json=NO_REPOS)
    if request.url.host == "api.github.com":
        return httpx.Response(200, json=[])
    return httpx.Response(200, json={"hits": [], "nbHits": 0})


def story_windows(requests):
    """(start, end) dates of each HN story request's created_at_i window."""
    out = []
    for r in requests:
        if r.url.host == "hn.algolia.com" and r.url.params.get("tags") == "story" \
                and r.url.path.endswith("/search_by_date"):
            lo, hi = r.url.params["numericFilters"].split(",")
            bounds = (lo.removeprefix("created_at_i>="), hi.removeprefix("created_at_i<"))
            out.append(tuple(datetime.fromtimestamp(int(b), UTC).date() for b in bounds))
    return out


class FakeLLM:
    """ask_json stand-in: every item in a batch is tech and belongs to one new topic."""

    def __init__(self):
        self.calls = 0

    def __call__(self, system, prompt, schema, effort="low", max_tokens=4000):
        self.calls += 1
        ids = [int(i) for i in re.findall(r'"item_id": (\d+)', prompt)]
        new = {"name": "Nostr Relays", "description": "Nostr relays.", "kind": "course",
               "topic_type": "framework_tool"}
        return {"items": [{"item_id": i, "tech": True, "topic_id": None, "new_topic": new}
                          for i in ids]}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    # No Curator and no CSV snapshot unless a test sets one, whatever this machine has.
    for name in ("CURATOR_URL", "CURATOR_ACCESS_KEY", "CURATOR_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CATALOG_CSV", str(tmp_path / "no_catalog.csv"))
    # Live runs write briefs: a canned reply, never a real LLM. No Slack unless a test sets it.
    monkeypatch.setattr(brief_mod, "ask_json", BriefLLM())
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)


class BriefLLM:
    """brief.ask_json stand-in: records calls, cites nothing."""

    def __init__(self):
        self.calls = 0

    def __call__(self, system, prompt, schema, effort="low", max_tokens=4000):
        self.calls += 1
        return {"why_rising": [], "who": "Developers.", "lab_outline": ["Run a relay"]}


class FakeSlack:
    """slack_sdk.WebClient stand-in that records chat_postMessage calls."""

    def __init__(self):
        self.calls = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True, "ts": f"100.{len(self.calls):04d}"}


DIGEST_CFG = {
    "briefs_per_day": 5, "resend": {"mention_ratio": 2.0, "min_days": 3},
    "slack": {"course_channel": "C-COURSE", "security_channel": "C-SEC"},
    "ghsa": {"enabled": True, "ecosystems": ["pip", "npm"], "severities": ["high", "critical"]},
}


def counts(db):
    return {t: db.execute(f"select count(*) as n from {t}").fetchone()["n"]
            for t in ("raw_items", "topics", "item_topics")}


def test_run_end_to_end_with_fixtures(db, monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(cluster_mod, "ask_json", llm)
    client, requests = mock_client()

    run_id = pipeline.run(db, AS_OF, client=client)

    run = db.execute("select * from runs where run_id = %s", (run_id,)).fetchone()
    assert run["mode"] == "live" and run["as_of"] == AS_OF and run["finished_at"] is not None
    assert set(run["sources_done"]) == {"hn", "ghsa", "github"}
    scores = db.execute("select t.name, s.priority, s.breakdown from topic_scores s join topics t"
                        " using (topic_id) where s.run_id = %s", (run_id,)).fetchall()
    assert [s["name"] for s in scores] == ["Nostr Relays"]
    assert scores[0]["priority"] > 0
    # The stub puts the HN stories and GitHub repos in one topic: two sources, licence check.
    assert scores[0]["breakdown"]["urgency"]["sources"] == ["github", "hn"]
    assert scores[0]["breakdown"]["relevance"]["third_check"] == "licence"
    # prior_fn is bound to the same client: one Algolia count for the new topic (nbHits 99).
    topic = db.execute("select prior_year_mentions from topics").fetchone()
    assert topic["prior_year_mentions"] == 99
    assert llm.calls == 1
    before = counts(db)

    again = pipeline.run(db, AS_OF, client=client)  # Review Focus 2: a re-run adds nothing

    assert again != run_id
    assert counts(db) == before
    n = db.execute("select run_id, count(*) as n from topic_scores group by run_id"
                   " order by run_id").fetchall()
    assert [r["n"] for r in n] == [1, 1]


# --- catalog coverage (SKILLS-133090) ------------------------------------------------------

class FakeCatalog:
    """A catalog with one course whose skill is the fixture topic, or one that is down."""
    source, snapshot = "csv", "2026-04-02"

    def __init__(self, down=False, undated=()):
        self.down = down
        self.terms = []
        self.undated_items = set(undated)

    def search(self, term):
        self.terms.append(term)
        if self.down:
            raise CatalogError("curator unreachable")
        return [CatalogItem("Nostr 101", ["Nostr Relays"], "", date(2025, 1, 1), "course")]


def _score_row(db, run_id):
    return db.execute("select coverage, labels, breakdown from topic_scores"
                      " where run_id = %s", (run_id,)).fetchone()


def test_run_scores_coverage_with_the_catalog(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    client, _ = mock_client()
    cat = FakeCatalog()

    run_id = pipeline.run(db, AS_OF, client=client, catalog_fn=lambda c: cat)

    row = _score_row(db, run_id)
    assert cat.terms == ["Nostr Relays"]  # the display name, as Curator's q needs it
    assert row["coverage"] == "covered" and "already covered" in row["labels"]
    assert row["breakdown"]["relevance"]["gap"] == 0.1
    assert row["breakdown"]["coverage_items"][0]["name"] == "Nostr 101"
    assert (row["breakdown"]["catalog_source"], row["breakdown"]["catalog_snapshot"]) == (
        "csv", "2026-04-02")
    assert "catalog_undated" not in row["breakdown"]


def test_run_records_undated_catalog_items(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    client, _ = mock_client()
    cat = FakeCatalog(undated=["Untimed Workshop", "Odd Dates Lab"])

    run_id = pipeline.run(db, AS_OF, client=client, catalog_fn=lambda c: cat)

    assert _score_row(db, run_id)["breakdown"]["catalog_undated"] == 2


def test_run_without_any_catalog_records_coverage_not_checked(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    client, _ = mock_client()

    run_id = pipeline.run(db, AS_OF, client=client)  # no Curator variables, no CSV file

    row = _score_row(db, run_id)
    assert row["coverage"] == "none"
    assert row["breakdown"]["catalog_source"] is None
    assert row["breakdown"]["catalog_snapshot"] is None


def test_run_uses_the_csv_snapshot_from_env(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    monkeypatch.setenv("CATALOG_CSV", str(FIXTURES / "catalog" / "catalog_sample.csv"))
    client, _ = mock_client()

    run_id = pipeline.run(db, AS_OF, client=client)

    row = _score_row(db, run_id)
    assert row["coverage"] == "none"  # the invented catalog has nothing on Nostr
    assert row["breakdown"]["catalog_source"] == "csv"


def test_catalog_error_falls_back_to_no_coverage_with_one_warning(db, monkeypatch, caplog):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    client, _ = mock_client()

    run_id = pipeline.run(db, AS_OF, client=client, catalog_fn=lambda c: FakeCatalog(down=True))

    row = _score_row(db, run_id)
    assert row["coverage"] == "none" and row["breakdown"]["catalog_source"] is None
    warnings = [r for r in caplog.records if r.levelname == "WARNING"
                and "catalog coverage" in r.getMessage()]  # not the "not sent" warning
    assert len(warnings) == 1 and "curator unreachable" in warnings[0].getMessage()
    run = db.execute("select finished_at from runs where run_id = %s", (run_id,)).fetchone()
    assert run["finished_at"] is not None


def test_live_run_collects_two_days_and_backtest_one(db):
    calls = []
    client, requests = mock_client(empty)

    pipeline.run(db, AS_OF, client=client, cluster_fn=lambda *a: calls.append(a))
    live = story_windows(requests)
    requests.clear()
    pipeline.run(db, AS_OF, mode="backtest", client=client, cluster_fn=lambda *a: calls.append(a))

    assert live == [(AS_OF - timedelta(days=1), AS_OF + timedelta(days=1))]
    assert story_windows(requests) == [(AS_OF, AS_OF + timedelta(days=1))]
    assert [c[2] for c in calls] == [AS_OF, AS_OF]


def test_sources_limit_what_is_collected(db):
    client, requests = mock_client(empty)

    run_id = pipeline.run(db, AS_OF, mode="backtest", client=client, cluster_fn=lambda *a: None,
                          sources=("hn",))
    pipeline.backfill(db, AS_OF, days=2, client=client, cluster_fn=lambda *a: None,
                      sources=("hn",))

    assert {r.url.host for r in requests} == {"hn.algolia.com"}
    assert db.execute("select sources_done from runs where run_id = %s",
                      (run_id,)).fetchone()["sources_done"] == ["hn"]
    with pytest.raises(ValueError, match="not enabled"):
        pipeline.run(db, AS_OF, client=client, cluster_fn=lambda *a: None, sources=("x",))


def test_stages_limit_what_runs(db):
    calls = []
    client, requests = mock_client(empty)

    run_id = pipeline.run(db, AS_OF, mode="backtest", client=client,
                          cluster_fn=lambda *a: calls.append(a), stages=("signals", "score"))

    assert requests == [] and calls == []
    assert db.execute("select finished_at from runs where run_id = %s",
                      (run_id,)).fetchone()["finished_at"] is not None


def test_backfill_collects_window_once_and_clusters_oldest_first(db):
    calls = []
    client, requests = mock_client(empty)

    pipeline.backfill(db, AS_OF, days=3, client=client,
                      cluster_fn=lambda con, run_id, day: calls.append((run_id, day)))

    runs = db.execute("select run_id, mode, as_of, finished_at from runs").fetchall()
    assert len(runs) == 1 and runs[0]["mode"] == "backfill"
    assert runs[0]["as_of"] == AS_OF - timedelta(days=1) and runs[0]["finished_at"]
    assert story_windows(requests) == [(AS_OF - timedelta(days=3), AS_OF)]
    assert calls == [(runs[0]["run_id"], AS_OF - timedelta(days=d)) for d in (3, 2, 1)]
    assert db.execute("select count(*) as n from topic_scores").fetchone()["n"] == 0


def test_backfill_and_backtest_runs_never_collect_live_only_sources(db):
    # GitHub stars are today's totals, so only live runs collect them by default.
    assert "github" in pipeline.enabled_sources() and "github" in pipeline.LIVE_ONLY_SOURCES
    client, requests = mock_client(respond)

    pipeline.backfill(db, AS_OF, days=3, client=client, cluster_fn=lambda *a: None)
    pipeline.run(db, AS_OF, mode="backtest", client=client, cluster_fn=lambda *a: None)

    assert not [r for r in requests if r.url.path == "/search/repositories"]
    assert {r.url.host for r in requests} == {"hn.algolia.com", "api.github.com"}  # advisories
    assert all(set(r["sources_done"]) == {"hn", "ghsa"}
               for r in db.execute("select sources_done from runs"))
    assert db.execute("select count(*) as n from raw_items where source = 'github'"
                      ).fetchone()["n"] == 0


def test_backfill_collects_github_when_asked_explicitly(db):
    client, requests = mock_client(empty)
    pipeline.backfill(db, AS_OF, days=1, client=client, cluster_fn=lambda *a: None,
                      sources=("hn", "github"))
    assert [r.url.path for r in requests if r.url.host == "api.github.com"] == \
        ["/search/repositories"]


def test_backfill_items_qualify_as_their_comments_arrive(db, monkeypatch):
    """A story posted on day 1 with its comments on day 2 is clustered on day 2, not before."""
    seen = []
    monkeypatch.setattr(cluster_mod, "ask_json", lambda s, prompt, *a, **k: (
        seen.append(prompt) or {"items": []}))
    posted = datetime(2025, 12, 8, 12, tzinfo=UTC)
    commented = datetime(2025, 12, 9, 12, tzinfo=UTC)

    def handler(request):
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json=NO_REPOS)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=[])
        if request.url.params.get("tags") == "comment":
            hits = [{"objectID": f"c{i}", "story_id": 1, "created_at_i": int(commented.timestamp())}
                    for i in range(12)]
            return httpx.Response(200, json={"hits": hits, "nbHits": len(hits)})
        hit = {"objectID": "1", "title": "Late bloomer", "url": "https://example.com/x",
               "created_at_i": int(posted.timestamp()), "points": 1, "num_comments": 12,
               "author": "someone"}
        return httpx.Response(200, json={"hits": [hit], "nbHits": 1})

    client, _ = mock_client(handler)
    by_day = []
    real = cluster_mod.cluster

    def spy(con, run_id, as_of, **kw):
        before = len(seen)
        real(con, run_id, as_of, prior_fn=lambda t, d: 0)
        by_day.append((as_of, len(seen) - before))

    pipeline.backfill(db, date(2025, 12, 10), days=3, client=client, cluster_fn=spy)

    assert by_day == [(date(2025, 12, 7), 0), (date(2025, 12, 8), 0), (date(2025, 12, 9), 1)]


def test_default_cluster_fn_binds_prior_fn_to_client(monkeypatch):
    got = {}
    monkeypatch.setattr(pipeline.hn, "prior_mentions",
                        lambda client, terms, before: got.update(c=client, t=terms, b=before) or 5)
    client = object()

    fn = pipeline.default_cluster_fn(client)

    assert fn.func is cluster_mod.cluster
    assert fn.keywords["prior_fn"](["MCP"], AS_OF) == 5
    assert got == {"c": client, "t": ["MCP"], "b": AS_OF}


# --- security, brief and digest stages (SKILLS-133092) -------------------------------------

def _rows(db, table, run_id):
    return db.execute(f"select * from {table} where run_id = %s", (run_id,)).fetchall()


def test_default_stages_end_with_security_brief_digest():
    assert pipeline.STAGES == ("collect", "cluster", "signals", "score", "security", "brief",
                               "digest")


def test_live_run_briefs_the_top_topics_and_posts_the_digest(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    llm = BriefLLM()
    monkeypatch.setattr(brief_mod, "ask_json", llm)
    client, _ = mock_client()
    slack = FakeSlack()

    run_id = pipeline.run(db, AS_OF, client=client, slack_client=slack, digest_cfg=DIGEST_CFG)

    (brief,) = _rows(db, "briefs", run_id)
    assert brief["kind"] == "brief" and llm.calls == 1
    course = [s for s in _rows(db, "sends", run_id) if s["kind"] == "course"]
    assert [(s["topic_id"], s["brief_id"], s["status"]) for s in course] == [
        (brief["topic_id"], brief["brief_id"], "sent")]
    course_posts = [c for c in slack.calls if c["channel"] == "C-COURSE"]
    assert slack.calls[0] is course_posts[0]  # the course digest goes first
    assert len(course_posts) == 2 and course_posts[1]["thread_ts"] == "100.0001"
    assert course_posts[1]["text"] == "Brief: Nostr Relays"


def test_live_run_briefs_at_most_briefs_per_day(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    client, _ = mock_client()

    run_id = pipeline.run(db, AS_OF, client=client, slack_client=FakeSlack(),
                          digest_cfg={**DIGEST_CFG, "briefs_per_day": 0})

    assert _rows(db, "briefs", run_id) == []


def test_backtest_never_briefs_or_posts(db, monkeypatch):
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    monkeypatch.setattr(brief_mod, "ask_json",
                        lambda *a, **k: pytest.fail("backtests must not call the LLM"))
    for name in ("write_briefs", "send_digests", "select_topics"):
        monkeypatch.setattr(pipeline, name, lambda *a, n=name, **k: pytest.fail(f"{n} called"))
    client, _ = mock_client()
    slack = FakeSlack()

    run_id = pipeline.run(db, AS_OF, mode="backtest", client=client, slack_client=slack,
                          digest_cfg=DIGEST_CFG)

    assert slack.calls == []
    assert _rows(db, "briefs", run_id) == [] and _rows(db, "sends", run_id) == []
    assert db.execute("select finished_at from runs where run_id = %s",
                      (run_id,)).fetchone()["finished_at"] is not None


@pytest.mark.parametrize("token,channels", [
    (None, DIGEST_CFG["slack"]),
    ("xoxb-test", {"course_channel": "", "security_channel": "C-SEC"}),
])
def test_live_run_without_slack_skips_the_digest_with_one_warning(
        db, monkeypatch, caplog, token, channels):
    """Briefs exist to be posted: without Slack, no brief is written (no LLM spend) either."""
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    llm = BriefLLM()
    monkeypatch.setattr(brief_mod, "ask_json", llm)
    if token:
        monkeypatch.setenv("SLACK_BOT_TOKEN", token)
    client, _ = mock_client()
    slack = FakeSlack()
    caplog.set_level("INFO", logger="radar.scout.pipeline")

    run_id = pipeline.run(db, AS_OF, client=client, slack_client=slack,
                          digest_cfg={**DIGEST_CFG, "slack": channels})

    assert slack.calls == [] and _rows(db, "sends", run_id) == []
    assert _rows(db, "briefs", run_id) == [] and llm.calls == 0
    assert _rows(db, "topic_scores", run_id)  # there was a topic to brief
    skipped = [r for r in caplog.records if "digest not sent" in r.getMessage()]
    assert len(skipped) == 1 and skipped[0].levelname == "WARNING"


def test_rerun_of_a_sent_day_posts_nothing_new(db, monkeypatch):
    """Review Focus 2: a second run of the same as_of finds every topic already sent today."""
    monkeypatch.setattr(cluster_mod, "ask_json", FakeLLM())
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    client, _ = mock_client()
    slack = FakeSlack()

    pipeline.run(db, AS_OF, client=client, slack_client=slack, digest_cfg=DIGEST_CFG)
    posted = len(slack.calls)
    again = pipeline.run(db, AS_OF, client=client, slack_client=slack, digest_cfg=DIGEST_CFG)

    assert posted > 0 and len(slack.calls) == posted
    assert _rows(db, "briefs", again) == []


# --- CLI ---------------------------------------------------------------------------------

class FakeCon:
    def close(self):
        pass


@pytest.fixture
def wired(monkeypatch):
    """Replace the database and the pipeline with recorders; return the call log."""
    log = []
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret
    monkeypatch.setattr(cli, "connect", lambda *a, **k: FakeCon())
    monkeypatch.setattr(cli, "migrate", lambda con: log.append(("migrate",)) or [])
    monkeypatch.setattr(cli.pipeline, "run", lambda con, as_of, **k: log.append(("run", as_of, k)))
    monkeypatch.setattr(cli.pipeline, "backfill",
                        lambda con, as_of, days=30, **k: log.append(("backfill", as_of, days)))
    return log


def test_cli_run_defaults_to_yesterday_utc(wired):
    cli.main(["run"])

    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    assert wired == [("run", yesterday, {})]


def test_cli_commands(wired):
    cli.main(["init-db"])
    cli.main(["run", "--as-of", "2026-12-01"])
    cli.main(["backfill", "--as-of", "2026-12-01", "--days", "7"])

    assert wired == [("migrate",), ("run", date(2026, 12, 1), {}),
                     ("backfill", date(2026, 12, 1), 7)]


def test_cli_backfill_needs_as_of(wired):
    with pytest.raises(SystemExit):
        cli.main(["backfill"])


def test_cli_slack_starts_socket_mode_with_the_app_token(monkeypatch):
    started = []
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")  # pragma: allowlist secret
    monkeypatch.setattr(cli, "build_app", lambda con_factory: ("app", con_factory))

    class Handler:
        def __init__(self, app, token):
            started.append((app[0], app[1] is cli.connect, token))

        def start(self):
            started.append("started")

    monkeypatch.setattr(cli, "SocketModeHandler", Handler)

    cli.main(["slack"])

    assert started == [("app", True, "xapp-test"), "started"]


def test_cli_slack_needs_the_app_token(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    with pytest.raises(SystemExit, match="SLACK_APP_TOKEN"):
        cli.main(["slack"])
