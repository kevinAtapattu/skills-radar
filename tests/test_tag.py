import sqlite3

from radar.reach.tag import PROMPT_FILE, TAGS, untagged


def test_prompt_explains_every_tag_value():
    prompt = PROMPT_FILE.read_text()
    missing = [v for values in TAGS.values() for v in values if f"- {v}:" not in prompt]
    assert not missing


def test_untagged_skips_tagged_and_empty_posts():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        create table posts (platform, post_id, text, posted_at);
        insert into posts values ('instagram', '1', 'done', '2025'), ('instagram', '2', 'new', '2025'),
                                 ('instagram', '3', '  ', '2025');
    """)
    untagged(con)
    con.execute("insert into post_tags (platform, post_id, prompt) values ('instagram', '1', ?)", (PROMPT_FILE.stem,))
    con.execute("insert into post_tags (platform, post_id, prompt) values ('instagram', '2', 'tag_post_v0')")
    assert untagged(con).post_id.tolist() == ["2"]
