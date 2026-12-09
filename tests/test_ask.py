import sqlite3

import pandas as pd

from radar.reach import ask


def stats_db():
    con = sqlite3.connect(":memory:")
    pd.DataFrame([
        {"platform": "linkedin", "feature": "format", "group": "image", "low_confidence": True},
        {"platform": "linkedin", "feature": "hashtag", "group": "#ai", "low_confidence": False},
        {"platform": "linkedin", "feature": "hashtag", "group": "#rare", "low_confidence": True},
        {"platform": "instagram", "feature": "format", "group": "reel", "low_confidence": False},
    ]).to_sql("reach_stats", con, index=False)
    return con


def test_stats_table_drops_small_hashtag_groups_only():
    assert ask.stats_table(stats_db()).group.tolist() == ["image", "#ai", "reel"]


def test_prompt_includes_research_notes_when_present(tmp_path, monkeypatch):
    monkeypatch.setattr(ask, "NOTES_FILE", tmp_path / "platform_notes.md")
    assert "None yet." in ask.build_prompt("hi", stats_db())
    ask.NOTES_FILE.write_text("Post at 9am")
    assert "Post at 9am" in ask.build_prompt("hi", stats_db())
