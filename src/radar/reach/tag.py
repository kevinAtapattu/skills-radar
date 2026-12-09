"""Tag each post's topic, purpose, hook and call to action with the LLM, into the post_tags table."""
import argparse
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from radar.common.llm import ask_json
from radar.reach.ingest import DB

PROMPT_FILE = Path("prompts/tag_post_v2.md")
CHUNK = 50
TAGS = {
    "topic": ["ai_general", "generative_ai_llms", "ai_agents", "data_science_ml", "programming",
              "web_dev", "cloud_devops", "it_ops", "cybersecurity", "careers_learning", "other"],
    "purpose": ["teach", "promote_course", "entertain", "news", "community"],
    "hook": ["question", "stat_or_number", "story", "bold_claim", "statement", "how_to", "joke_or_meme",
             "announcement", "none"],
    "cta": ["follow", "comment", "save_or_share", "visit_link", "enroll", "none"],
}
SCHEMA = {
    "type": "object",
    "properties": {tag: {"type": "string", "enum": values} for tag, values in TAGS.items()},
    "required": list(TAGS),
    "additionalProperties": False,
}


def tag_post(text, system):
    return ask_json(system, f"Post:\n<post>\n{text}\n</post>", SCHEMA)


def untagged(con):
    con.execute(f"create table if not exists post_tags (platform, post_id, {', '.join(TAGS)}, prompt)")
    # Tags from an older prompt version are redone.
    con.execute("delete from post_tags where prompt != ?", (PROMPT_FILE.stem,))
    return pd.read_sql("""
        select p.platform, p.post_id, p.text from posts p
        left join post_tags t using (platform, post_id)
        where t.post_id is null and coalesce(trim(p.text), '') != ''
        order by p.posted_at desc""", con)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="tag at most this many posts (newest first)")
    run(parser.parse_args().limit)


def run(limit=None):
    system = PROMPT_FILE.read_text()
    with sqlite3.connect(DB) as con:
        todo = untagged(con).head(limit)
        print(f"Tagging {len(todo)} posts...")
        # Saved in chunks so a failure part-way keeps the work already paid for.
        for start in range(0, len(todo), CHUNK):
            chunk = todo.iloc[start:start + CHUNK].reset_index(drop=True)
            with ThreadPoolExecutor(8) as pool:
                tags = pd.DataFrame(pool.map(lambda t: tag_post(t, system), chunk.text))
            rows = pd.concat([chunk[["platform", "post_id"]], tags], axis=1).assign(prompt=PROMPT_FILE.stem)
            rows.to_sql("post_tags", con, if_exists="append", index=False)
            con.commit()
            print(f"  saved {start + len(chunk)}/{len(todo)}")
            if limit:
                for text, t in zip(chunk.text, tags.itertuples()):
                    print(f"- {' '.join(text.split())[:90]}\n  {t.topic} | {t.purpose} | {t.hook} | {t.cta}")


if __name__ == "__main__":
    main()
