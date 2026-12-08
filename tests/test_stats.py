import pandas as pd

from radar.reach.stats import features, reach_stats


def post(platform, posted_at, reach, fmt="reel", text="", snapshot="2026-10-30"):
    return {"platform": platform, "posted_at": posted_at, "reach": reach, "format": fmt,
            "text": text, "snapshot_date": snapshot if platform == "instagram" else None}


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
