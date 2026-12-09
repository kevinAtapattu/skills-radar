import sqlite3

import pandas as pd

from radar.reach.advise import platform_stats


def test_platform_stats_keep_one_platform_and_drop_small_hashtags():
    con = sqlite3.connect(":memory:")
    pd.DataFrame([
        {"platform": "linkedin", "feature": "format", "group": "image", "low_confidence": True},
        {"platform": "linkedin", "feature": "hashtag", "group": "#ai", "low_confidence": False},
        {"platform": "linkedin", "feature": "hashtag", "group": "#rare", "low_confidence": True},
        {"platform": "instagram", "feature": "format", "group": "reel", "low_confidence": False},
    ]).to_sql("reach_stats", con, index=False)
    assert platform_stats(con, "linkedin").group.tolist() == ["image", "#ai"]
