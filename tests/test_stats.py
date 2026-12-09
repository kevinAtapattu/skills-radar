import pandas as pd

from radar.reach.stats import features, reach_stats


def post(platform, posted_at, reach, fmt="reel", text="", shares=0, snapshot="2026-10-30"):
    return {"platform": platform, "posted_at": posted_at, "reach": reach, "format": fmt, "text": text,
            "shares": shares, "saves": 0, "comments": 0, "likes": 0,
            "snapshot_date": snapshot if platform == "instagram" else None}


def test_instagram_time_is_toronto_and_linkedin_date_is_kept():
    posts = pd.DataFrame([
        post("instagram", "2026-03-03T02:00:00+0000", 1),  # 9pm Monday in Toronto
        post("linkedin", "2026-03-03", 1),
    ])
    f = features(posts)
    assert list(f.weekday) == ["Monday", "Tuesday"]
    assert f.time_of_day[0] == "evening (17-23)"
    assert pd.isna(f.time_of_day[1])


def test_stats_compare_within_year_drop_new_posts_and_flag_small_groups():
    posts = pd.DataFrame([
        post("instagram", "2025-01-01T12:00:00+0000", 100, "reel"),
        post("instagram", "2025-01-02T12:00:00+0000", 300, "carousel"),
        post("instagram", "2026-10-29T12:00:00+0000", 9999, "carousel"),  # one day old: dropped
    ])
    s = reach_stats(posts).set_index(["feature", "group"])
    assert s.loc[("format", "carousel"), "n"] == 1
    assert s.loc[("format", "carousel"), "relative_reach"] == 1.5
    assert s.loc[("format", "reel"), "relative_reach"] == 0.5
    assert s.low_confidence.all()


def test_hashtags_count_once_per_post_and_engagement_is_per_1k_reach():
    posts = pd.DataFrame([
        post("instagram", "2025-01-01T12:00:00+0000", 100, text="#AI #ai #cloud", shares=5),
        post("instagram", "2025-01-02T12:00:00+0000", 300, text="#ai", shares=1),
    ])
    s = reach_stats(posts).query("feature == 'hashtag'").set_index("group")
    assert s.loc["#ai", "n"] == 2
    assert s.loc["#ai", "shares_per_1k"] == 15.0
    assert s.loc["#cloud", "n"] == 1


def test_drops_impossible_reach_and_old_instagram():
    posts = pd.DataFrame([
        post("instagram", "2024-06-01T12:00:00+0000", 100),
        {**post("instagram", "2025-06-01T12:00:00+0000", 100), "likes": 500},
        post("instagram", "2025-06-02T12:00:00+0000", 100, fmt="image"),
    ])
    assert reach_stats(posts).query("feature == 'format'").group.tolist() == ["image"]


def test_tags_are_grouped_and_untagged_posts_skipped():
    posts = pd.DataFrame([
        {**post("instagram", "2025-01-01T12:00:00+0000", 100), "topic": "ai_agents"},
        post("instagram", "2025-01-02T12:00:00+0000", 300),
    ])
    s = reach_stats(posts).query("feature == 'topic'")
    assert s.group.tolist() == ["ai_agents"]
    assert s.n.tolist() == [1]
