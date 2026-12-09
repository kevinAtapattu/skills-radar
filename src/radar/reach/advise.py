"""Tips for one draft post, grounded in our reach stats and the platform notes."""
import argparse
import json
import sqlite3
from pathlib import Path

import pandas as pd

from radar.common.llm import ask_json
from radar.reach.ingest import DB
from radar.reach.tag import PROMPT_FILE as TAG_PROMPT_FILE, tag_post

PROMPT_FILE = Path("prompts/advise_v1.md")
SCHEMA = {
    "type": "object",
    "properties": {"tips": {"type": "array", "items": {
        "type": "object",
        "properties": {"tip": {"type": "string"}, "evidence": {"type": "string"}},
        "required": ["tip", "evidence"],
        "additionalProperties": False,
    }}},
    "required": ["tips"],
    "additionalProperties": False,
}


def platform_stats(con, platform):
    # Small hashtag groups are left out: hundreds of one-off tags would drown the useful rows.
    return pd.read_sql("""select * from reach_stats where platform = ?
                          and not (feature = 'hashtag' and low_confidence)""", con, params=(platform,))


def advise(draft, platform, con):
    tags = tag_post(draft, TAG_PROMPT_FILE.read_text())
    prompt = (f"Platform: {platform}\nDraft tags: {json.dumps(tags)}\n<draft>\n{draft}\n</draft>\n\n"
              f"Our stats:\n{platform_stats(con, platform).to_csv(index=False)}")
    return tags, ask_json(PROMPT_FILE.read_text(), prompt, SCHEMA, effort="medium")["tips"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=["instagram", "linkedin"])
    parser.add_argument("draft", help="the draft text, or a short description of what you want to post")
    args = parser.parse_args()
    with sqlite3.connect(DB) as con:
        tags, tips = advise(args.draft, args.platform, con)
    print("Your draft: " + " | ".join(tags.values()) + "\n")
    for i, t in enumerate(tips, 1):
        print(f"{i}. {t['tip']}\n   Based on: {t['evidence']}\n")
    print("Based on our past posts. Correlation, not guaranteed results.")


if __name__ == "__main__":
    main()
