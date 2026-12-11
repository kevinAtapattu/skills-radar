"""BullMQ queues and workers (spec §6.1): `radar.scout.queues` and `radar.scout.worker`.

Queue tests use a real Redis (TEST_REDIS_URL, default the compose `redis` service on
localhost:6380) with a unique key prefix per test, and skip when it is unreachable (CI runs
a Redis service, and fails on skips). Stage work is stubbed; the bookkeeping (`runs`) is
real, in the test's own Postgres schema.
"""
import asyncio
import os
import time
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
import redis as redis_py
from bullmq import Queue
from psycopg.types.json import Jsonb

from radar.common.db import connect
from radar.scout import brief as brief_mod
from radar.scout import cli, pipeline, queues, worker
from radar.scout.runs import start_run

AS_OF = date(2026, 12, 9)
WEEK = 7 * 24 * 60 * 60


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AUTHOR_SALT", "test-salt")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)


@pytest.fixture
def redis_url(monkeypatch):
    """REDIS_URL set to the test Redis and a fresh key prefix; the prefix's keys are deleted
    after the test. Skips when Redis is unreachable."""
    url = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380")
    r = redis_py.Redis.from_url(url)
    try:
        r.ping()
    except redis_py.ConnectionError as e:
        pytest.skip(f"test Redis unreachable ({url}); run `docker compose up -d redis`: {e}")
    prefix = f"test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("REDIS_URL", url)
    monkeypatch.setattr(queues, "PREFIX", prefix)
    yield url
    for key in r.scan_iter(f"{prefix}:*"):
        r.delete(key)
    r.close()


@pytest.fixture
def opened(db, db_url, monkeypatch):
    """Point every connection queues and worker open at the test's schema; return them."""
    schema = db.execute("select current_schema() as s").fetchone()["s"]
    cons = []

    def factory():
        con = connect(db_url, schema)
        cons.append(con)
        return con

    monkeypatch.setattr(queues, "connect", factory)
    monkeypatch.setattr(worker, "connect", factory)
    return cons


async def jobs(stage, *states):
    q = Queue(queues.QUEUES[stage], {"connection": os.environ["REDIS_URL"],
                                     "prefix": queues.PREFIX})
    try:
        return await q.getJobs(list(states or ("waiting",)))
    finally:
        await q.close()


def run_row(db, run_id):
    db.commit()
    return db.execute("select * from runs where run_id = %s", (run_id,)).fetchone()


# --- queue names and job options -----------------------------------------------------------

def test_queue_names_follow_core_services():
    assert queues.QUEUES == {
        "collect": "scout.collect-queue", "cluster": "topics.cluster-queue",
        "signals": "topics.signal-queue", "score": "topics.score-queue",
        "brief": "briefs.write-queue", "digest": "digests.send-queue"}
    assert queues.JOB_OPTS == {"removeOnComplete": {"age": WEEK}, "removeOnFail": {"age": WEEK}}


def test_job_options_retry_only_collect_and_generate_ids():
    collect, cluster = queues.job_opts("collect"), queues.job_opts("cluster")

    assert collect["attempts"] == 3
    assert collect["backoff"] == {"type": "exponential", "delay": 30000}
    assert "attempts" not in cluster and "backoff" not in cluster
    for opts in (collect, cluster):
        assert opts["removeOnComplete"] == {"age": WEEK} and opts["removeOnFail"] == {"age": WEEK}
    assert collect["jobId"] != cluster["jobId"] != queues.job_opts("cluster")["jobId"]


def test_redis_url_defaults_to_localhost(monkeypatch):
    assert queues.redis_url() == "redis://localhost:6379"
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379")
    assert queues.redis_url() == "redis://redis:6379"


# --- trigger -------------------------------------------------------------------------------

def test_trigger_enqueues_one_collect_per_source(db, opened, redis_url):
    run_id = asyncio.run(queues.trigger(AS_OF))

    run = run_row(db, run_id)
    assert run["mode"] == "live" and run["as_of"] == AS_OF and run["finished_at"] is None
    got = asyncio.run(jobs("collect"))
    assert sorted(j.data["source"] for j in got) == sorted(pipeline.enabled_sources())
    for j in got:
        assert j.data == {"run_id": run_id, "source": j.data["source"]}
        assert j.opts["attempts"] == 3 and j.opts["removeOnComplete"] == {"age": WEEK}
    assert all(c.closed for c in opened)


def test_trigger_defaults_to_yesterday_utc(db, opened, redis_url):
    run_id = asyncio.run(queues.trigger())

    assert run_row(db, run_id)["as_of"] == datetime.now(UTC).date() - timedelta(days=1)


# --- collect fan-in ------------------------------------------------------------------------

def test_last_collect_enqueues_cluster_once(db, opened, redis_url, monkeypatch):
    collected = []
    monkeypatch.setattr(pipeline, "collect", lambda con, run_id, source, as_of, client, days:
                        collected.append((source, as_of, days)) or 0)
    run_id = start_run(db, AS_OF, "live")
    sources = pipeline.enabled_sources()
    assert len(sources) > 1  # otherwise this test proves nothing

    async def all_collects():  # concurrently, as the collect worker runs them
        await asyncio.gather(*(worker.process("collect", {"run_id": run_id, "source": s})
                               for s in sources))
    asyncio.run(all_collects())

    assert sorted(collected) == sorted((s, AS_OF, pipeline.LIVE_DAYS) for s in sources)
    assert set(run_row(db, run_id)["sources_done"]) == set(sources)
    (cluster,) = asyncio.run(jobs("cluster"))
    assert cluster.data == {"run_id": run_id}


def test_collect_before_the_last_enqueues_nothing(db, opened, redis_url, monkeypatch):
    monkeypatch.setattr(pipeline, "collect", lambda *a, **k: 0)
    run_id = start_run(db, AS_OF, "live")

    asyncio.run(worker.process("collect", {"run_id": run_id, "source": "hn"}))

    assert asyncio.run(jobs("cluster")) == []


# --- the whole chain -----------------------------------------------------------------------

def test_stage_chain_runs_end_to_end_through_redis(db, opened, redis_url, monkeypatch,
                                                   tmp_path):
    """trigger → collect per source → cluster → signals → score (+ security) → brief →
    digest → finish_run, through real queues and `worker.main`, with stubbed stage work."""
    calls = []
    monkeypatch.setattr(pipeline, "collect", lambda con, run_id, source, *a, **k:
                        calls.append(("collect", source)) or 0)
    for name in ("cluster", "signals", "score", "security", "brief", "digest"):
        monkeypatch.setitem(pipeline.STAGE_FNS, name,
                            lambda con, run_id, as_of, ctx, n=name:
                            calls.append((n, run_id, as_of, ctx.mode)))
    monkeypatch.setattr(worker, "HEARTBEAT", tmp_path / "heartbeat")

    async def scenario():
        stop = asyncio.Event()
        main = asyncio.create_task(worker.main(stop))
        run_id = await queues.trigger(AS_OF)
        deadline = time.monotonic() + 30
        while run_row(db, run_id)["finished_at"] is None and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        stop.set()
        await main
        return run_id

    run_id = asyncio.run(scenario())

    assert run_row(db, run_id)["finished_at"] is not None
    sources = pipeline.enabled_sources()
    assert sorted(c[1] for c in calls[:len(sources)]) == sorted(sources)
    assert calls[len(sources):] == [(n, run_id, AS_OF, "live") for n in
                                    ("cluster", "signals", "score", "security", "brief",
                                     "digest")]
    # Jobs carry only ids; the data lives in the tables.
    for stage in queues.QUEUES:
        done = asyncio.run(jobs(stage, "completed"))
        assert done, stage
        for j in done:
            assert set(j.data) == ({"run_id", "source"} if stage == "collect" else {"run_id"})
            assert j.data["run_id"] == run_id
    assert (tmp_path / "heartbeat").exists()


# --- live-only gating, as in pipeline.run --------------------------------------------------

def test_brief_and_digest_stages_skip_without_slack(db, opened, monkeypatch, caplog):
    for name in ("write_briefs", "send_digests"):
        monkeypatch.setattr(pipeline, name, lambda *a, n=name, **k: pytest.fail(f"{n} called"))
    run_id = start_run(db, AS_OF, "live")
    caplog.set_level("INFO", logger="radar.scout.pipeline")

    after_brief = worker.run_stage("brief", {"run_id": run_id})
    after_digest = worker.run_stage("digest", {"run_id": run_id})

    assert after_brief == [("digest", {"run_id": run_id})] and after_digest == []
    assert run_row(db, run_id)["finished_at"] is not None
    skipped = [r for r in caplog.records if "digest not sent" in r.getMessage()]
    assert len(skipped) == 1


def test_digest_stage_posts_with_slack_set(db, opened, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    cfg = {"briefs_per_day": 5, "resend": {"mention_ratio": 2.0, "min_days": 3},
           "slack": {"course_channel": "C-COURSE", "security_channel": "C-SEC"},
           "ghsa": {"enabled": True, "ecosystems": ["pip"], "severities": ["high"]}}
    monkeypatch.setattr(pipeline, "load_digest_config", lambda: cfg)
    sent = []
    monkeypatch.setattr(pipeline, "send_digests", lambda con, run_id, as_of, client, c, **k:
                        sent.append((run_id, as_of, c, k)))
    monkeypatch.setattr(pipeline.slack, "web_client", lambda *a: "slack-client")
    run_id = start_run(db, AS_OF, "live")

    worker.run_stage("digest", {"run_id": run_id})

    # Alerts are selected by send_digests under the day's lock (no in-memory hand-off).
    assert sent == [(run_id, AS_OF, cfg, {"alerts": None, "news": None})]


# --- briefs.write-queue jobs from the Slack buttons ----------------------------------------

class FakeSlack:
    def __init__(self):
        self.posts = []

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"200.{len(self.posts):04d}"}


def _send(db):
    """A posted course send of a scored topic with a brief, as the digest leaves it."""
    run_id = start_run(db, AS_OF, "live")
    tid = db.execute("insert into topics (name, canonical_name, kind, topic_type, first_seen)"
                     " values ('Jev', 'jev', 'course', 'framework_tool', %s)"
                     " returning topic_id", (AS_OF,)).fetchone()["topic_id"]
    db.execute("insert into topic_scores (run_id, topic_id, as_of, priority, n, u, r, t,"
               " coverage, stage, labels, breakdown) values (%s, %s, %s, 0.5, 1, 0.5, 1, 1,"
               " 'none', 'emerging', %s, %s)",
               (run_id, tid, AS_OF, ["framework_tool"], Jsonb({"catalog_source": None})))
    send_id = db.execute(
        "insert into sends (run_id, topic_id, channel, slack_ts, status, kind)"
        " values (%s, %s, 'C-COURSE', '100.0001', 'sent', 'course') returning send_id",
        (run_id, tid)).fetchone()["send_id"]
    db.commit()
    return {"topic_id": tid, "run_id": run_id, "send_id": send_id}


def test_brief_job_is_written_and_posted_threaded(db, opened, monkeypatch):
    job = {"kind": "brief", **_send(db)}
    monkeypatch.setattr(brief_mod, "ask_json", lambda *a, **k: {
        "why_rising": [], "who": "Data engineers.", "lab_outline": ["Install Jev"]})
    client = FakeSlack()
    monkeypatch.setattr(worker, "slack_client", lambda: client)

    assert worker.run_stage("brief", job) == []  # a button's brief doesn't continue the chain

    (post,) = client.posts
    assert post["channel"] == "C-COURSE" and post["thread_ts"] == "100.0001"
    assert "Data engineers." in str(post["blocks"])
    assert run_row(db, job["run_id"])["finished_at"] is None


def test_deep_dive_job_replies_when_web_search_is_not_approved(db, opened, monkeypatch):
    monkeypatch.delenv("SCOUT_WEB_SEARCH", raising=False)
    job = {"kind": "deep_dive", **_send(db)}
    client = FakeSlack()
    monkeypatch.setattr(worker, "slack_client", lambda: client)

    worker.run_stage("brief", job)

    (post,) = client.posts
    assert post["thread_ts"] == "100.0001"
    assert post["text"].startswith("Deep dives need web search approval")


def test_enqueue_job_puts_button_jobs_on_the_brief_queue(redis_url):
    job = {"kind": "brief", "topic_id": 1, "run_id": 2, "send_id": 3}

    queues.enqueue_job("briefs.write-queue", job)

    (got,) = asyncio.run(jobs("brief"))
    assert got.data == job and got.opts.get("attempts", 0) <= 1  # no retries
    with pytest.raises(ValueError, match="unknown queue"):
        queues.enqueue_job("topics.score-queue", job)


# --- connections and heartbeat -------------------------------------------------------------

def test_each_job_opens_and_closes_its_own_connection(db, opened, monkeypatch):
    monkeypatch.setitem(pipeline.STAGE_FNS, "signals", lambda *a: None)

    def boom(*a):
        raise RuntimeError("cluster failed")
    monkeypatch.setitem(pipeline.STAGE_FNS, "cluster", boom)
    run_id = start_run(db, AS_OF, "live")

    worker.run_stage("signals", {"run_id": run_id})
    with pytest.raises(RuntimeError, match="cluster failed"):
        worker.run_stage("cluster", {"run_id": run_id})

    assert len(opened) == 2 and opened[0] is not opened[1]
    assert all(c.closed for c in opened)


def test_heartbeat_is_touched_after_a_failed_job_and_while_idle(monkeypatch, tmp_path):
    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(worker, "HEARTBEAT", beat)
    monkeypatch.setattr(worker, "IDLE_BEAT", 0.05)

    async def fail(stage, data):
        raise RuntimeError("stage failed")
    monkeypatch.setattr(worker, "process", fail)

    class Job:
        data = {"run_id": 1}

    with pytest.raises(RuntimeError):
        asyncio.run(worker.handler("cluster")(Job(), "token"))
    assert beat.exists()

    beat.unlink()

    async def idle():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.heartbeat(stop))
        await asyncio.sleep(0.01)
        first = beat.exists()
        beat.unlink()
        await asyncio.sleep(0.15)
        stop.set()
        await task
        return first, beat.exists()

    assert asyncio.run(idle()) == (True, True)


# --- CLI -----------------------------------------------------------------------------------

@pytest.fixture
def cli_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")  # pragma: allowlist secret


def test_cli_trigger_and_worker(cli_env, monkeypatch, capsys):
    calls = []

    async def trigger(as_of=None):
        calls.append(("trigger", as_of))
        return 7

    async def main():
        calls.append(("worker",))
    monkeypatch.setattr(cli.queues, "trigger", trigger)
    monkeypatch.setattr(cli.worker, "main", main)

    cli.main(["trigger"])
    cli.main(["trigger", "--as-of", "2026-12-01"])
    cli.main(["worker"])

    assert calls == [("trigger", None), ("trigger", date(2026, 12, 1)), ("worker",)]
    assert "run 7 triggered" in capsys.readouterr().out


def test_cli_slack_uses_the_queue_when_redis_url_is_set(cli_env, monkeypatch):
    built = []
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")  # pragma: allowlist secret
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379")
    monkeypatch.setattr(cli, "build_app", lambda *a: built.append(a) or "app")

    class Handler:
        def __init__(self, app, token):
            pass

        def start(self):
            pass
    monkeypatch.setattr(cli, "SocketModeHandler", Handler)

    cli.main(["slack"])

    assert built == [(cli.connect, queues.enqueue_job)]
