"""Postgres connection and a minimal migration runner for the scout.

The reach side stays on SQLite until it moves; nothing here touches it.
"""
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

# Repo root is three levels above src/radar/common/, so this works from any cwd.
MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations" / "scout"


def connect(url: str | None = None, schema: str | None = None) -> psycopg.Connection:
    """Open a connection to `url` (default: $DATABASE_URL) that returns rows as dicts.

    With `schema`, the schema is created if needed and put first on the search_path,
    so a backtest or test can work in its own schema without touching live data.
    """
    con = psycopg.connect(url or os.environ["DATABASE_URL"], row_factory=dict_row)
    if schema:
        con.execute(sql.SQL("create schema if not exists {}").format(sql.Identifier(schema)))
        con.execute(sql.SQL("set search_path to {}, public").format(sql.Identifier(schema)))
        con.commit()
    return con


def migrate(con: psycopg.Connection, folder: Path = MIGRATIONS) -> list[str]:
    """Apply each `*.sql` file in `folder` not yet applied, in name order.

    Each file is committed in its own transaction together with its `schema_migrations`
    row, so a failing file leaves the earlier ones applied and the connection idle.
    Raises FileNotFoundError when `folder` is missing or has no `*.sql` files.
    Returns the names applied by this call (empty when already up to date).
    """
    files = sorted(Path(folder).glob("*.sql"))
    if not files:
        what = "no *.sql files in" if Path(folder).is_dir() else "missing migrations folder"
        raise FileNotFoundError(f"{what} {Path(folder).resolve()}")
    con.execute("create table if not exists schema_migrations"
                " (name text primary key, applied_at timestamptz not null default now())")
    con.commit()
    done = {r["name"] for r in con.execute("select name from schema_migrations")}
    con.commit()  # end the implicit transaction so each file below gets a real one, not a savepoint
    applied = []
    for path in files:
        if path.name in done:
            continue
        with con.transaction():
            con.execute(path.read_text())
            con.execute("insert into schema_migrations (name) values (%s)", (path.name,))
        applied.append(path.name)
    return applied
