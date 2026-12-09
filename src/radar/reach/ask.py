"""Answer a team member's message (a draft to improve or a question about what works) from our reach stats."""
import argparse
import sqlite3
from pathlib import Path

import pandas as pd

from radar.common.llm import ask_json
from radar.reach.ingest import DB

PROMPT_FILE = Path("prompts/ask_v2.md")
SCHEMA = {
    "type": "object",
    "properties": {"reply": {"type": "string"}},
    "required": ["reply"],
    "additionalProperties": False,
}


def stats_table(con):
    # Small hashtag groups are left out: hundreds of one-off tags would drown the useful rows.
    return pd.read_sql("select * from reach_stats where not (feature = 'hashtag' and low_confidence)", con)


def answer(message, con):
    prompt = f"Our stats:\n{stats_table(con).to_csv(index=False)}\n<message>\n{message}\n</message>"
    return ask_json(PROMPT_FILE.read_text(), prompt, SCHEMA, effort="medium")["reply"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("message", help="what a team member would write to the bot")
    args = parser.parse_args()
    with sqlite3.connect(DB) as con:
        print(answer(args.message, con))


if __name__ == "__main__":
    main()
