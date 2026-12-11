"""`radar-scout worker`: one BullMQ worker per scout queue, each job one pipeline stage.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.1. A job runs the same stage
functions as `pipeline.run` (`pipeline.STAGE_FNS`) on its own database connection, then
queues the next stage with only the `run_id`:

    collect (one job per source) → the last one queues cluster → signals → score (+ the
    security selection) → brief → digest, which finishes the run

Brief and digest do nothing unless the run is live and Slack is set up, as in
`pipeline.run`. A briefs.write-queue job with a `kind` comes from a Slack button: it writes
the brief or deep dive and posts it in the topic's thread (`slack_app.run_job`), and ends
there. Stage work is blocking, so it runs in a thread and the event loop stays free to renew
job locks. After each job, and every minute while idle, the worker touches HEARTBEAT for the
container's liveness check.

The worker checks AUTHOR_SALT and ANTHROPIC_API_KEY when it starts. A job that still exits
(`require_env` raises SystemExit, e.g. a button job without SLACK_BOT_TOKEN) fails as a
RuntimeError: only that job fails, never the worker's event loop and the jobs running with it.
"""
import asyncio
import logging
import signal
from pathlib import Path

from bullmq import Worker

from radar.common import slack
from radar.common.config import require_env
from radar.common.db import connect
from radar.scout import pipeline, queues, slack_app
from radar.scout.collect import make_client
from radar.scout.runs import finish_run

HEARTBEAT = Path("/tmp/heartbeat")
IDLE_BEAT = 60  # seconds between heartbeats while no job finishes
CONCURRENCY = {"collect": 5}  # 1 for the others
# What each queue's job runs, and the queue it hands the run to.
RUNS = {"cluster": ("cluster",), "signals": ("signals",), "score": ("score", "security"),
        "brief": ("brief",), "digest": ("digest",)}
NEXT = {"cluster": "signals", "signals": "score", "score": "brief", "brief": "digest"}

log = logging.getLogger(__name__)


def slack_client():
    """The Slack client for button jobs (needs SLACK_BOT_TOKEN)."""
    return slack.web_client()


def _run(con, run_id: int) -> dict:
    row = con.execute("select as_of, mode from runs where run_id = %s", (run_id,)).fetchone()
    con.commit()
    if row is None:
        raise LookupError(f"no run {run_id}")
    return row


def run_stage(stage: str, data: dict) -> list[tuple[str, dict]]:
    """Run one `stage` job on a connection of its own; return the jobs to queue next.

    The connection is closed after the job whatever happens, so nothing (an open
    transaction, a session advisory lock left by a failed unlock) outlives it. SystemExit
    (a missing environment variable) is raised as RuntimeError, so it fails only this job.
    """
    try:
        return _run_stage(stage, data)
    except SystemExit as e:
        raise RuntimeError(str(e)) from e


def _run_stage(stage: str, data: dict) -> list[tuple[str, dict]]:
    con = connect()
    try:
        if stage == "brief" and "kind" in data:  # a Slack button's brief or deep dive
            slack_app.run_job(con, slack_client(), data)
            return []
        run_id = data["run_id"]
        run = _run(con, run_id)
        client = make_client()
        try:
            ctx = pipeline.make_context(run["mode"], client)
            if stage == "collect":
                last = pipeline.collect_source(con, run_id, run["as_of"], ctx, data["source"])
                return [("cluster", {"run_id": run_id})] if last else []
            if stage == "brief":
                pipeline.note_not_posting(ctx, run["as_of"])
            for name in RUNS[stage]:
                pipeline.STAGE_FNS[name](con, run_id, run["as_of"], ctx)
        finally:
            client.close()
        if stage == "digest":
            finish_run(con, run_id)
            return []
        return [(NEXT[stage], {"run_id": run_id})]
    finally:
        con.close()


async def process(stage: str, data: dict) -> None:
    """Run a `stage` job in a thread, then queue what follows it."""
    log.info("%s %s started", stage, data)
    for nxt, payload in await asyncio.to_thread(run_stage, stage, data):
        await queues.enqueue(nxt, payload)
    log.info("%s %s done", stage, data)


def touch() -> None:
    HEARTBEAT.touch()


def handler(stage: str):
    """The BullMQ processor for `stage`'s queue: `process`, then the heartbeat."""
    async def handle(job, token):
        try:
            await process(stage, job.data)
        finally:
            touch()
    return handle


async def heartbeat(stop: asyncio.Event) -> None:
    """Touch HEARTBEAT now and every IDLE_BEAT seconds until `stop` is set."""
    while not stop.is_set():
        touch()
        try:
            await asyncio.wait_for(stop.wait(), IDLE_BEAT)
        except TimeoutError:
            pass


def _on_failed(stage: str):
    def failed(job, err):
        log.error("%s job %s %s failed: %s", stage, job.id, job.data, err, exc_info=err)
    return failed


async def main(stop: asyncio.Event | None = None) -> None:
    """Consume every scout queue until `stop` is set (default: on SIGTERM or SIGINT).

    Exits at once naming AUTHOR_SALT or ANTHROPIC_API_KEY when either is unset (collect and
    cluster need them).
    """
    require_env("AUTHOR_SALT", "ANTHROPIC_API_KEY")
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    workers = []
    for stage, name in queues.QUEUES.items():
        w = Worker(name, handler(stage),
                   {**queues.connection_opts(), "concurrency": CONCURRENCY.get(stage, 1)})
        w.on("failed", _on_failed(stage))
        workers.append(w)
    log.info("scout worker listening on %s", ", ".join(queues.QUEUES.values()))
    beat = asyncio.create_task(heartbeat(stop))
    try:
        await stop.wait()
    finally:
        stop.set()
        await beat
        await asyncio.gather(*(w.close() for w in workers))
        log.info("scout worker stopped")
