"""`radar-scout`: set up the scout database and run scout days from the command line.

    radar-scout init-db
    radar-scout run [--as-of YYYY-MM-DD]
    radar-scout backfill --as-of YYYY-MM-DD [--days N]

Needs DATABASE_URL (and AUTHOR_SALT to collect). Dates are UTC days.
"""
import argparse
from datetime import UTC, date, datetime, timedelta

from radar.common.config import require_env
from radar.common.db import connect, migrate
from radar.scout import pipeline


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
    return p


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    require_env("DATABASE_URL")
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
