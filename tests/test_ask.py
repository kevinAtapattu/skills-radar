import sqlite3

import pandas as pd

from radar.reach.ask import stats_table


def test_stats_table_drops_small_hashtag_groups_only():
    con = sqlite3.connect(":memory:")
    pd.DataFrame([
        {"platform": "linkedin", "feature": "format", "group": "image", "low_confidence": True},
        {"platform": "linkedin", "feature": "hashtag", "group": "#ai", "low_confidence": False},
        {"platform": "linkedin", "feature": "hashtag", "group": "#rare", "low_confidence": True},
        {"platform": "instagram", "feature": "format", "group": "reel", "low_confidence": False},
    ]).to_sql("reach_stats", con, index=False)
    assert stats_table(con).group.tolist() == ["image", "#ai", "reel"]
