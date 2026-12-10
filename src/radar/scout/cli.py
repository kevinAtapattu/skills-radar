"""`radar-scout`: set up the scout database and run scout days from the command line.

    radar-scout init-db
    radar-scout run [--as-of YYYY-MM-DD]
    radar-scout backfill --as-of YYYY-MM-DD [--days N]
    radar-scout backtest --from YYYY-MM-DD --to YYYY-MM-DD [--schema S] [--llm]
    radar-scout backtest --all [--windows NAME[,NAME]] [--llm]
    radar-scout slack

Needs DATABASE_URL (and AUTHOR_SALT to collect). Dates are UTC days. `run` posts the digests
when SLACK_BOT_TOKEN and the channels in config/sources.yaml are set; `slack` listens for the
digest buttons in Socket Mode and needs SLACK_BOT_TOKEN and SLACK_APP_TOKEN.
"""
import argparse
import sys
from datetime import UTC, date, datetime, timedelta

from slack_bolt.adapter.socket_mode import SocketModeHandler

from radar.common.config import require_env
from radar.common.db import connect, migrate
from radar.scout import backtest, pipeline
from radar.scout.slack_app import build_app


def yesterday() -> date:
    """Yesterday in UTC: the latest day that is complete, so the default `as_of`."""
    return datetime.now(UTC).date() - timedelta(days=1)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="radar-scout", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="apply the scout migrations")
    run = sub.add_parser("run", help="run one scout day in-process (live mode)")
    run.add_argument("--as-of", type=date.fromisoformat, default=None,
                     help="the day to treat as today (default: yesterday, UTC)")
    bf = sub.add_parser("backfill", help="collect and cluster the days before --as-of")
    bf.add_argument("--as-of", type=date.fromisoformat, required=True)
    bf.add_argument("--days", type=int, default=30)
    bt = sub.add_parser("backtest", help="replay past days in a bt_* schema and write a report")
    bt.add_argument("--from", dest="start", type=date.fromisoformat)
    bt.add_argument("--to", dest="end", type=date.fromisoformat)
    bt.add_argument("--all", action="store_true",
                    help="replay every window in backtest/windows.yaml and pool the results")
    bt.add_argument("--windows", type=lambda v: [n.strip() for n in v.split(",") if n.strip()],
                    default=None, metavar="NAME[,NAME]",
                    help="with --all: only these windows from backtest/windows.yaml")
    bt.add_argument("--schema", default=None,
                    help="schema to recreate; must start with bt_ (default: bt_<from>_<to>)")
    bt.add_argument("--llm", action="store_true",
                    help="cluster with the LLM instead of backtest/topics.yaml keywords")
    sub.add_parser("slack", help="handle the digest buttons (Slack Socket Mode; runs until ^C)")
    return p


def _backtest(args, parser: argparse.ArgumentParser) -> None:
    """Run one window (--from/--to) or every window (--all); opens its own connections."""
    if args.all:
        if args.start or args.end or args.schema:
            parser.error("--all takes no --from, --to or --schema")
        metrics = backtest.run_all(keyword=not args.llm, names=args.windows)
    else:
        if args.windows is not None:
            parser.error("--windows needs --all")
        if not (args.start and args.end):
            parser.error("backtest needs --from and --to, or --all")
        if args.llm and (warning := backtest.llm_warning(args.end)):
            print(warning, file=sys.stderr)
        metrics = backtest.run_backtest(args.start, args.end, schema=args.schema,
                                        keyword=not args.llm)
    print(f"recall@{metrics.get('k')}: {metrics.get('recall_at_k')}"
          f" (n={metrics.get('recall_n')})")


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    require_env("DATABASE_URL")
    if args.command == "backtest":
        _backtest(args, parser)
        return
    if args.command == "slack":
        env = require_env("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
        SocketModeHandler(build_app(connect), env["SLACK_APP_TOKEN"]).start()
        return
    con = connect()
    try:
        if args.command == "init-db":
            applied = migrate(con)
            print(f"applied: {', '.join(applied)}" if applied else "already up to date")
        elif args.command == "run":
            run_id = pipeline.run(con, args.as_of or yesterday())
            print(f"run {run_id} finished")
        elif args.command == "backfill":
            pipeline.backfill(con, args.as_of, days=args.days)
            print(f"backfilled {args.days} days before {args.as_of}")
    finally:
        con.close()
