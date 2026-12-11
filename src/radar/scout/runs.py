"""Run bookkeeping in the `runs` table. Each call commits, so parallel workers see it."""
from datetime import UTC, date, datetime, timedelta


def yesterday() -> date:
    """Yesterday in UTC: the latest day that is complete, so the default `as_of`."""
    return datetime.now(UTC).date() - timedelta(days=1)


def start_run(con, as_of: date, mode: str) -> int:
    """Create a run for `as_of` in `mode` ('live', 'backtest' or 'backfill') and return its id."""
    run_id = con.execute("insert into runs (as_of, mode) values (%s, %s) returning run_id",
                         (as_of, mode)).fetchone()["run_id"]
    con.commit()
    return run_id


def source_done(con, run_id: int, source: str, expected: set[str]) -> bool:
    """Mark `source` done for the run; return True when every source in `expected` is done.

    The update locks the run row, so of two workers finishing at once only the later one
    sees every source done. Marking a source twice doesn't add a duplicate entry.
    """
    done = con.execute("""
        update runs
        set sources_done = case when %(source)s = any(sources_done) then sources_done
                                else array_append(sources_done, %(source)s) end
        where run_id = %(run_id)s
        returning sources_done
    """, {"source": source, "run_id": run_id}).fetchone()["sources_done"]
    con.commit()
    return expected <= set(done)


def finish_run(con, run_id: int) -> None:
    """Record when the run finished."""
    con.execute("update runs set finished_at = now() where run_id = %s", (run_id,))
    con.commit()
