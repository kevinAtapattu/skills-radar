"""Run a whole scout day in-process, with no queue: collect, cluster, signals, score, then
the security alerts, briefs and Slack digests.

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.1 (pipeline) and §7 (backfill).
The CLI, the backtest and the tests use `run`; the queue workers (`radar.scout.worker`) call
the same `STAGE_FNS`, one job per stage. Only live runs write briefs (LLM calls) or post to
Slack; backtests never do.
"""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial

import httpx
from psycopg.types.json import Jsonb

from radar.common import slack
from radar.scout import cluster
from radar.scout.brief import write_brief
from radar.scout.catalog import CatalogError, catalog_from_env, coverage
from radar.scout.collect import LIVE_ONLY_SOURCES, collect, enabled_sources, hn, make_client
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


def _sources(sources: tuple[str, ...] | None, live: bool = True) -> tuple[str, ...]:
    """`sources`, or every enabled source when None (without LIVE_ONLY_SOURCES unless `live`);
    raises if one is not enabled. Explicit `sources` are used as given."""
    enabled = enabled_sources()
    if sources is None:
        return tuple(s for s in enabled if live or s not in LIVE_ONLY_SOURCES)
    if bad := sorted(set(sources) - set(enabled)):
        raise ValueError(f"sources {bad} are not enabled in config/sources.yaml")
    return tuple(sources)


def _collect_one(con, run_id: int, as_of: date, client: httpx.Client, days: int,
                 source: str, sources: tuple[str, ...]) -> bool:
    """Collect `source` and mark it done; True when every one of `sources` is done."""
    collect(con, run_id, source, as_of, client, days=days)
    return source_done(con, run_id, source, set(sources))


def _collect_all(con, run_id: int, as_of: date, client: httpx.Client, days: int,
                 sources: tuple[str, ...]) -> None:
    for source in sources:
        _collect_one(con, run_id, as_of, client, days, source, sources)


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


# --- stages: one function per stage, shared by `run` and the queue workers -----------------

@dataclass
class Context:
    """What a run's stages share: settings, clients and, in-process, the security results.

    `cfg` is `load_digest_config()`'s shape. `alerts` and `news` are set by the security
    stage and handed to the digest, which re-checks them under its lock; a worker's digest
    job starts with a fresh context, so the digest selects them itself.
    """
    mode: str
    client: httpx.Client
    cfg: dict
    sources: tuple[str, ...]
    cluster_fn: ClusterFn
    catalog_fn: CatalogFn
    slack_client: object = None
    alerts: list | None = None
    news: list | None = None

    @property
    def days(self) -> int:
        """Days to collect: live runs re-fetch the day before too."""
        return LIVE_DAYS if self.mode == "live" else 1

    @property
    def missing(self) -> list[str]:
        return _slack_missing(self.cfg)

    @property
    def posting(self) -> bool:
        """Briefs exist to be posted: both need a live run and Slack set up."""
        return self.mode == "live" and not self.missing


def make_context(mode: str, client: httpx.Client, *, cluster_fn: ClusterFn | None = None,
                 catalog_fn: CatalogFn | None = None, sources: tuple[str, ...] | None = None,
                 slack_client=None, digest_cfg: dict | None = None) -> Context:
    """A Context with `run()`'s defaults: every enabled source, LLM clustering through
    `client`, `catalog_from_env`, `load_digest_config()`."""
    return Context(mode=mode, client=client,
                   cfg=digest_cfg if digest_cfg is not None else load_digest_config(),
                   sources=_sources(sources, live=mode == "live"),
                   cluster_fn=cluster_fn or default_cluster_fn(client),
                   catalog_fn=catalog_fn or catalog_from_env, slack_client=slack_client)


def collect_source(con, run_id: int, as_of: date, ctx: Context, source: str) -> bool:
    """Collect one source (a collect job); True when it was the run's last one."""
    return _collect_one(con, run_id, as_of, ctx.client, ctx.days, source, ctx.sources)


def stage_collect(con, run_id: int, as_of: date, ctx: Context) -> None:
    for source in ctx.sources:
        collect_source(con, run_id, as_of, ctx, source)


def stage_cluster(con, run_id: int, as_of: date, ctx: Context) -> None:
    ctx.cluster_fn(con, run_id, as_of)


def stage_signals(con, run_id: int, as_of: date, ctx: Context) -> None:
    compute_signals(con, run_id, as_of)


def stage_score(con, run_id: int, as_of: date, ctx: Context) -> None:
    score_with_catalog(con, run_id, as_of, ctx.catalog_fn(ctx.client))


def stage_security(con, run_id: int, as_of: date, ctx: Context) -> None:
    """Select the day's advisories and "in the news" topics (reads only) into `ctx`."""
    ctx.alerts = select_alerts(con, run_id, as_of, ctx.cfg["ghsa"])
    ctx.news = security_news(con, run_id, as_of, ctx.cfg["ghsa"], alerts=ctx.alerts)
    con.commit()
    log.info("security: %d alerts, %d news topics for %s", len(ctx.alerts), len(ctx.news),
             as_of)


def stage_brief(con, run_id: int, as_of: date, ctx: Context) -> None:
    if ctx.posting:
        write_briefs(con, run_id, as_of, ctx.cfg)


def stage_digest(con, run_id: int, as_of: date, ctx: Context) -> None:
    if ctx.posting:
        send_digests(con, run_id, as_of, ctx.slack_client or slack.web_client(), ctx.cfg,
                     alerts=ctx.alerts, news=ctx.news)


def note_not_posting(ctx: Context, as_of: date) -> None:
    """Log one info line when a live run can't post (no briefs, no digest)."""
    if ctx.mode == "live" and ctx.missing:
        log.info("briefs and digest not sent for %s: %s not set", as_of, ", ".join(ctx.missing))


STAGE_FNS = {"collect": stage_collect, "cluster": stage_cluster, "signals": stage_signals,
             "score": stage_score, "security": stage_security, "brief": stage_brief,
             "digest": stage_digest}


def run(con, as_of: date, mode: str = "live", client: httpx.Client | None = None,
        cluster_fn: ClusterFn | None = None, stages: tuple = STAGES,
        sources: tuple[str, ...] | None = None,
        catalog_fn: CatalogFn | None = None, slack_client=None,
        digest_cfg: dict | None = None) -> int:
    """Run `stages` for `as_of` in a new run of `mode` ('live' or 'backtest'); return its id.

    Live runs collect the trailing 2 UTC days, backtests only `as_of`. `sources` limits the
    collectors (default: every enabled source, without LIVE_ONLY_SOURCES (GitHub) unless
    `mode` is live; replays pass `("hn",)`). `cluster_fn(con,
    run_id, as_of)` defaults to LLM clustering via `default_cluster_fn(client)`.
    `catalog_fn(client)` returns the catalog for coverage, or None; it defaults to
    `catalog_from_env` (Curator, else the CSV snapshot, else none). Re-running the same
    `as_of` makes a new run but no new items or topics (each stage is idempotent).

    `security` selects the day's advisories (reads only). Only in live runs with
    SLACK_BOT_TOKEN and both channels set (otherwise one info line is logged): `brief` writes
    briefs for the top `briefs_per_day` topics, and `digest` posts both Slack digests with
    `slack_client` (default `web_client()`). `digest_cfg` defaults to `load_digest_config()`.
    """
    sources = _sources(sources, live=mode == "live")
    own_client = client is None
    client = client or make_client()
    try:
        ctx = make_context(mode, client, cluster_fn=cluster_fn, catalog_fn=catalog_fn,
                           sources=sources, slack_client=slack_client, digest_cfg=digest_cfg)
        run_id = start_run(con, as_of, mode)
        for stage in STAGES:
            if stage == "brief" and {"brief", "digest"} & set(stages):
                note_not_posting(ctx, as_of)
            if stage in stages:
                STAGE_FNS[stage](con, run_id, as_of, ctx)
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
    `sources` limits the collectors as in `run()`; by default LIVE_ONLY_SOURCES (GitHub,
    whose stars are today's totals) are left out, so no future counts reach a past day.
    """
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    sources = _sources(sources, live=False)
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
