"""Run a whole scout day in-process, with no queue: collect, cluster, signals, score, then
the security alerts, briefs and Slack digests.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.1 (pipeline) and §7 (backfill).
The CLI, the backtest and the tests use this; the queue workers will wrap the same stages.
Only live runs write briefs (LLM calls) or post to Slack; backtests never do.
"""
import logging
from collections.abc import Callable
from datetime import date, timedelta
from functools import partial

import httpx
from psycopg.types.json import Jsonb

from radar.common import slack
from radar.scout import cluster
from radar.scout.brief import write_brief
from radar.scout.catalog import CatalogError, catalog_from_env, coverage
from radar.scout.collect import collect, enabled_sources, hn, make_client
from radar.scout.digest import load_digest_config, select_topics, send_digests
from radar.scout.runs import finish_run, source_done, start_run
from radar.scout.score import score_topics
from radar.scout.security import security_news, select_alerts
from radar.scout.signals import compute_signals

STAGES = ("collect", "cluster", "signals", "score", "security", "brief", "digest")
# Live runs re-fetch yesterday too, so stories posted late that day get their comments.
LIVE_DAYS = 2

ClusterFn = Callable[..., object]  # cluster_fn(con, run_id, as_of)
CatalogFn = Callable[[httpx.Client], object]  # catalog_fn(client) -> catalog or None

log = logging.getLogger(__name__)


def default_cluster_fn(client: httpx.Client) -> ClusterFn:
    """LLM clustering with `prior_fn` counting past HN mentions through `client`."""
    def prior_fn(terms: list[str], as_of: date) -> int:
        return hn.prior_mentions(client, terms, as_of)
    return partial(cluster.cluster, prior_fn=prior_fn)


def _sources(sources: tuple[str, ...] | None) -> tuple[str, ...]:
    """`sources`, or every enabled source when None; raises if one is not enabled."""
    enabled = enabled_sources()
    if sources is None:
        return tuple(enabled)
    if bad := sorted(set(sources) - set(enabled)):
        raise ValueError(f"sources {bad} are not enabled in config/sources.yaml")
    return tuple(sources)


def _collect_all(con, run_id: int, as_of: date, client: httpx.Client, days: int,
                 sources: tuple[str, ...]) -> None:
    for source in sources:
        collect(con, run_id, source, as_of, client, days=days)
        source_done(con, run_id, source, set(sources))


def score_with_catalog(con, run_id: int, as_of: date, catalog) -> int:
    """Score with catalog coverage, or with coverage `none` when `catalog` is None or fails.

    A catalog error (Curator down, unreadable CSV) logs one warning and rescores the run
    without coverage, so an outage never blocks a day; the breakdown then says coverage was
    not checked (`catalog_source` null). When the catalog has items with no usable release
    date, every breakdown also gets `catalog_undated` (their count): those items count on
    every day, so a backtest's coverage reflects today's catalog.
    """
    if catalog is not None:
        try:
            n = score_topics(con, run_id, as_of,
                             coverage_fn=lambda t, d: coverage(t, d, catalog),
                             catalog_source=catalog.source, catalog_snapshot=catalog.snapshot)
            if catalog.undated_items:
                con.execute("update topic_scores set breakdown = breakdown || %s"
                            " where run_id = %s",
                            (Jsonb({"catalog_undated": len(catalog.undated_items)}), run_id))
                con.commit()
            return n
        except CatalogError as e:
            con.rollback()
            log.warning("catalog coverage not checked for %s: %s", as_of, e)
    return score_topics(con, run_id, as_of)


def write_briefs(con, run_id: int, as_of: date, cfg: dict) -> list[int]:
    """Write briefs for the top `briefs_per_day` topics the digest will list; return their ids.

    A brief that fails (LLM error) is logged and skipped: the topic is still listed, with a
    Write brief button.
    """
    ids = []
    for row in select_topics(con, run_id, as_of, cfg)[:cfg["briefs_per_day"]]:
        try:
            ids.append(write_brief(con, row["topic_id"], run_id))
        except Exception:
            con.rollback()
            log.exception("brief for topic %s in run %s not written", row["topic_id"], run_id)
    return ids


def _slack_missing(cfg: dict) -> list[str]:
    """What the digest still needs: the bot token and both channels."""
    channels = cfg.get("slack") or {}
    missing = [] if slack.slack_configured() else [slack.TOKEN_ENV]
    return missing + [f"slack.{k}" for k in ("course_channel", "security_channel")
                      if not channels.get(k)]


def run(con, as_of: date, mode: str = "live", client: httpx.Client | None = None,
        cluster_fn: ClusterFn | None = None, stages: tuple = STAGES,
        sources: tuple[str, ...] | None = None,
        catalog_fn: CatalogFn | None = None, slack_client=None,
        digest_cfg: dict | None = None) -> int:
    """Run `stages` for `as_of` in a new run of `mode` ('live' or 'backtest'); return its id.

    Live runs collect the trailing 2 UTC days, backtests only `as_of`. `sources` limits the
    collectors (default: every enabled source; replays pass `("hn",)`). `cluster_fn(con,
    run_id, as_of)` defaults to LLM clustering via `default_cluster_fn(client)`.
    `catalog_fn(client)` returns the catalog for coverage, or None; it defaults to
    `catalog_from_env` (Curator, else the CSV snapshot, else none). Re-running the same
    `as_of` makes a new run but no new items or topics (each stage is idempotent).

    `security` selects the day's advisories (reads only). Only in live runs with
    SLACK_BOT_TOKEN and both channels set (otherwise one info line is logged): `brief` writes
    briefs for the top `briefs_per_day` topics, and `digest` posts both Slack digests with
    `slack_client` (default `web_client()`). `digest_cfg` defaults to `load_digest_config()`.
    """
    sources = _sources(sources)
    cfg = digest_cfg if digest_cfg is not None else load_digest_config()
    own_client = client is None
    client = client or make_client()
    cluster_fn = cluster_fn or default_cluster_fn(client)
    try:
        run_id = start_run(con, as_of, mode)
        if "collect" in stages:
            _collect_all(con, run_id, as_of, client, LIVE_DAYS if mode == "live" else 1,
                         sources)
        if "cluster" in stages:
            cluster_fn(con, run_id, as_of)
        if "signals" in stages:
            compute_signals(con, run_id, as_of)
        if "score" in stages:
            score_with_catalog(con, run_id, as_of, (catalog_fn or catalog_from_env)(client))
        alerts = news = None
        if "security" in stages:
            alerts = select_alerts(con, run_id, as_of, cfg["ghsa"])
            news = security_news(con, run_id, as_of, cfg["ghsa"], alerts=alerts)
            con.commit()
            log.info("security: %d alerts, %d news topics for %s", len(alerts), len(news), as_of)
        # Briefs exist to be posted: both stages need a live run and Slack set up.
        missing = _slack_missing(cfg)
        posting = mode == "live" and not missing
        if mode == "live" and missing and {"brief", "digest"} & set(stages):
            log.info("briefs and digest not sent for %s: %s not set", as_of,
                     ", ".join(missing))
        if "brief" in stages and posting:
            write_briefs(con, run_id, as_of, cfg)
        if "digest" in stages and posting:
            send_digests(con, run_id, as_of, slack_client or slack.web_client(), cfg,
                         alerts=alerts, news=news)
        finish_run(con, run_id)
    finally:
        if own_client:
            client.close()
    return run_id


def backfill(con, as_of: date, days: int = 30, client: httpx.Client | None = None,
             cluster_fn: ClusterFn | None = None,
             sources: tuple[str, ...] | None = None) -> None:
    """Collect `[as_of - days, as_of - 1]` in one 'backfill' run, then cluster it day by day.

    Days are clustered oldest first, each as its own `as_of`, so an item becomes a candidate
    on the day its comments pass the threshold, as it would have in a daily run. Nothing is
    scored, and signals are left to the first `run()`, which recomputes its whole window.
    `sources` limits the collectors as in `run()`.
    """
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    sources = _sources(sources)
    own_client = client is None
    client = client or make_client()
    cluster_fn = cluster_fn or default_cluster_fn(client)
    last = as_of - timedelta(days=1)
    try:
        run_id = start_run(con, last, "backfill")
        _collect_all(con, run_id, last, client, days, sources)
        for back in range(days, 0, -1):
            cluster_fn(con, run_id, as_of - timedelta(days=back))
        finish_run(con, run_id)
    finally:
        if own_client:
            client.close()
