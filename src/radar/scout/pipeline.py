"""Run a whole scout day in-process, with no queue: collect, cluster, signals, score.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.1 (pipeline) and §7 (backfill).
The CLI, the backtest and the tests use this; the queue workers will wrap the same stages.
"""
from collections.abc import Callable
from datetime import date, timedelta
from functools import partial

import httpx

from radar.scout import cluster
from radar.scout.collect import collect, enabled_sources, hn, make_client
from radar.scout.runs import finish_run, source_done, start_run
from radar.scout.score import score_topics
from radar.scout.signals import compute_signals

# Later PRs append "security", "brief" and "digest".
STAGES = ("collect", "cluster", "signals", "score")
# Live runs re-fetch yesterday too, so stories posted late that day get their comments.
LIVE_DAYS = 2

ClusterFn = Callable[..., object]  # cluster_fn(con, run_id, as_of)


def default_cluster_fn(client: httpx.Client) -> ClusterFn:
    """LLM clustering with `prior_fn` counting past HN mentions through `client`."""
    def prior_fn(terms: list[str], as_of: date) -> int:
        return hn.prior_mentions(client, terms, as_of)
    return partial(cluster.cluster, prior_fn=prior_fn)


def _collect_all(con, run_id: int, as_of: date, client: httpx.Client, days: int) -> None:
    sources = enabled_sources()
    for source in sources:
        collect(con, run_id, source, as_of, client, days=days)
        source_done(con, run_id, source, set(sources))


def run(con, as_of: date, mode: str = "live", client: httpx.Client | None = None,
        cluster_fn: ClusterFn | None = None, stages: tuple = STAGES) -> int:
    """Run `stages` for `as_of` in a new run of `mode` ('live' or 'backtest'); return its id.

    Live runs collect the trailing 2 UTC days, backtests only `as_of`. `cluster_fn(con,
    run_id, as_of)` defaults to LLM clustering via `default_cluster_fn(client)`. Re-running
    the same `as_of` makes a new run but no new items or topics (each stage is idempotent).
    """
    own_client = client is None
    client = client or make_client()
    cluster_fn = cluster_fn or default_cluster_fn(client)
    try:
        run_id = start_run(con, as_of, mode)
        if "collect" in stages:
            _collect_all(con, run_id, as_of, client, LIVE_DAYS if mode == "live" else 1)
        if "cluster" in stages:
            cluster_fn(con, run_id, as_of)
        if "signals" in stages:
            compute_signals(con, run_id, as_of)
        if "score" in stages:
            score_topics(con, run_id, as_of)
        finish_run(con, run_id)
    finally:
        if own_client:
            client.close()
    return run_id


def backfill(con, as_of: date, days: int = 30, client: httpx.Client | None = None,
             cluster_fn: ClusterFn | None = None) -> None:
    """Collect `[as_of - days, as_of - 1]` in one 'backfill' run, then cluster it day by day.

    Days are clustered oldest first, each as its own `as_of`, so an item becomes a candidate
    on the day its comments pass the threshold, as it would have in a daily run. Nothing is
    scored, and signals are left to the first `run()`, which recomputes its whole window.
    """
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    own_client = client is None
    client = client or make_client()
    cluster_fn = cluster_fn or default_cluster_fn(client)
    last = as_of - timedelta(days=1)
    try:
        run_id = start_run(con, last, "backfill")
        _collect_all(con, run_id, last, client, days)
        for back in range(days, 0, -1):
            cluster_fn(con, run_id, as_of - timedelta(days=back))
        finish_run(con, run_id)
    finally:
        if own_client:
            client.close()
