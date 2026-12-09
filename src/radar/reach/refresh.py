"""Monthly refresh: merge new exports, tag new posts, recompute stats, and redo the research notes if they're a month old."""
import argparse
import time
from pathlib import Path

from radar.reach import ingest, research, stats, tag
from radar.reach.ask import NOTES_FILE

RESEARCH_EVERY_DAYS = 28


def research_due():
    return not NOTES_FILE.exists() or time.time() - NOTES_FILE.stat().st_mtime > RESEARCH_EVERY_DAYS * 86400


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exports", nargs="*", type=Path, help="new Instagram .db or LinkedIn .xls/.xlsx exports")
    args = parser.parse_args()
    if args.exports:
        ingest.run(args.exports)
    tag.run()
    stats.main()
    if research_due():
        research.main()
    else:
        print(f"Research notes are under {RESEARCH_EVERY_DAYS} days old; skipped.")


if __name__ == "__main__":
    main()
