"""The scout's BullMQ queues (Redis): names, job options, `enqueue` and the daily `trigger`.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.1. Queue names and job options
follow core-services (`docs/JOBS.md`, `src/jobs/config.ts`): `<domain>.<action>-queue`,
`<domain>-<action>` job names, finished and failed jobs kept 7 days, no retries except
collect (outside APIs fail sometimes). A chain job's id is its stage and run
(`cluster-<run_id>`, `collect-<source>-<run_id>`), so BullMQ ignores a second add of it while
the first is kept, and one run's chain can't run twice (`enqueue` warns when that happens);
button jobs get a generated id. Jobs carry only ids (`run_id`, plus `source` for collect and
the button's ids for brief jobs); the data lives in the tables.
Redis is `REDIS_URL` (default redis://localhost:6379).
"""
import asyncio
import logging
import os
import uuid
from datetime import date

from bullmq import Queue

from radar.common.config import require_env
from radar.common.db import connect
from radar.scout.collect import enabled_sources
from radar.scout.runs import start_run, yesterday

QUEUES = {"collect": "scout.collect-queue", "cluster": "topics.cluster-queue",
          "signals": "topics.signal-queue", "score": "topics.score-queue",
          "brief": "briefs.write-queue", "digest": "digests.send-queue"}
JOB_NAMES = {"collect": "scout-collect", "cluster": "topic-cluster",
             "signals": "topic-signal", "score": "topic-score",
             "brief": "brief-write", "digest": "digest-send"}
_WEEK = 7 * 24 * 60 * 60
JOB_OPTS = {"removeOnComplete": {"age": _WEEK}, "removeOnFail": {"age": _WEEK}}
COLLECT_OPTS = {"attempts": 3, "backoff": {"type": "exponential", "delay": 30000}}
PREFIX = "bull"  # BullMQ's default key prefix; tests use their own
DEFAULT_REDIS_URL = "redis://localhost:6379"

log = logging.getLogger(__name__)


def redis_url() -> str:
    return os.environ.get("REDIS_URL") or DEFAULT_REDIS_URL


def connection_opts() -> dict:
    """The connection options every Queue and Worker of the scout uses."""
    return {"connection": redis_url(), "prefix": PREFIX}


def job_id(stage: str, data: dict) -> str:
    """`<stage>-<run_id>` (`collect-<source>-<run_id>`) for chain jobs, a uuid for a button's
    brief job (`kind` set). BullMQ ids can't contain ':'."""
    if "kind" in data:
        return uuid.uuid4().hex
    if stage == "collect":
        return f"collect-{data['source']}-{data['run_id']}"
    return f"{stage}-{data['run_id']}"


def job_opts(stage: str, data: dict) -> dict:
    """Job options for a `stage` job carrying `data`: JOB_OPTS and its id, plus retries for
    collect."""
    opts = {**JOB_OPTS, "jobId": job_id(stage, data)}
    if stage == "collect":
        opts.update(COLLECT_OPTS)
    return opts


async def enqueue(stage: str, data: dict) -> str:
    """Add a `stage` job carrying `data` (ids only); return its job id. Adding a chain job
    whose id is still kept (see `job_id`) adds nothing and logs a warning: after a Postgres
    reset, run ids restart at 1 and would match the ids Redis still keeps."""
    opts = job_opts(stage, data)
    queue = Queue(QUEUES[stage], connection_opts())
    try:
        kept = await queue.getJob(opts["jobId"])
        job = None if kept else await queue.add(JOB_NAMES[stage], data, opts)
    finally:
        await queue.close()
    if job is None:
        log.warning("job %s already exists in Redis (kept 7 days), nothing queued; if the "
                    "database was reset, flush Redis too (`docker compose exec redis "
                    "redis-cli FLUSHALL`)", opts["jobId"])
        return opts["jobId"]
    log.info("queued %s %s as job %s", stage, data, job.id)
    return job.id


async def trigger(as_of: date | None = None) -> int:
    """Create a live run for `as_of` (default: yesterday, UTC, the latest complete day) and
    enqueue one collect job per enabled source; return the run id.

    With no source enabled, clustering is queued at once (as `pipeline.run` would go on).
    Exits naming AUTHOR_SALT when it is unset, before creating the run: collecting needs it.
    """
    require_env("AUTHOR_SALT")
    as_of = as_of or yesterday()
    sources = enabled_sources()
    con = connect()
    try:
        run_id = start_run(con, as_of, "live")
    finally:
        con.close()
    for source in sources:
        await enqueue("collect", {"run_id": run_id, "source": source})
    if not sources:
        await enqueue("cluster", {"run_id": run_id})
    return run_id


def enqueue_job(queue: str, job: dict) -> None:
    """`slack_app`'s `enqueue(queue, job)` on Redis: puts a button's brief or deep-dive job
    on briefs.write-queue. Synchronous, for Bolt's listener threads."""
    if queue != QUEUES["brief"]:
        raise ValueError(f"unknown queue {queue!r}")
    asyncio.run(enqueue("brief", job))
