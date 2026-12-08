"""Plain reach stats per post feature, written to the reach_stats table in data/radar.db."""
import sqlite3
from math import inf

import pandas as pd

from radar.reach.ingest import DB

MIN_N = 10
MIN_AGE_DAYS = 7
TZ = "America/Toronto"
FEATURES = ["format", "weekday", "time_of_day", "caption_length", "hashtags"]


def features(posts):
    ig = posts.platform == "instagram"
    local = pd.to_datetime(posts.posted_at.where(ig), utc=True, format="ISO8601").dt.tz_convert(TZ)
    # LinkedIn exports a date only, so it has no time of day and its weekday is used as given.
    weekday = local.dt.day_name().where(ig, pd.to_datetime(posts.posted_at.where(~ig)).dt.day_name())
    text = posts.text.fillna("")
    return pd.DataFrame({
        "format": posts.format,
        "weekday": weekday,
        "time_of_day": pd.cut(local.dt.hour, [0, 6, 12, 17, 24], right=False,
                              labels=["night (0-5)", "morning (6-11)", "afternoon (12-16)", "evening (17-23)"]),
        "caption_length": pd.cut(text.str.len(), [0, 250, 750, inf], right=False,
                                 labels=["short (<250)", "medium (250-749)", "long (750+)"]),
        "hashtags": pd.cut(text.str.count(r"#\w+"), [0, 5, 8, 11, inf], right=False,
                           labels=["0-4", "5-7", "8-10", "11+"]),
    })


def reach_stats(posts):
    # Lifetime metrics: posts younger than a week haven't collected their reach yet.
    # shortcut: LinkedIn has no snapshot date, so its newest posts stay in; ask marketing for the export date.
    age = pd.to_datetime(posts.snapshot_date) - pd.to_datetime(posts.posted_at.str[:10])
    posts = posts[~(age < pd.Timedelta(days=MIN_AGE_DAYS))]
    # The account changes year to year, so each post is compared to its own platform-year median.
    year_median = posts.groupby([posts.platform, posts.posted_at.str[:4]]).reach.transform("median")
    f = features(posts).assign(platform=posts.platform, reach=posts.reach, relative=posts.reach / year_median)
    out = pd.concat(
        f.groupby(["platform", feature], observed=True)
        .agg(n=("reach", "size"), median_reach=("reach", "median"), relative_reach=("relative", "median"))
        .reset_index()
        .rename(columns={feature: "group"})
        .assign(feature=feature, group=lambda d: d.group.astype(str))
        for feature in FEATURES
    )
    out["relative_reach"] = out.relative_reach.round(2)
    out["low_confidence"] = out.n < MIN_N
    return out[["platform", "feature", "group", "n", "median_reach", "relative_reach", "low_confidence"]]


def main():
    with sqlite3.connect(DB) as con:
        stats = reach_stats(pd.read_sql("select * from posts", con))
        stats.to_sql("reach_stats", con, if_exists="replace", index=False)
    print("relative_reach: 1.0 = a typical post that year on that platform. * = fewer than 10 posts.\n")
    for (platform, feature), g in stats.groupby(["platform", "feature"], sort=False):
        print(f"{platform} / {feature}")
        for r in g.sort_values("relative_reach", ascending=False).itertuples():
            flag = " *" if r.low_confidence else ""
            print(f"  {r.group:<20} {r.relative_reach:>5}x  median {r.median_reach:>7.0f}  n={r.n}{flag}")
        print()


if __name__ == "__main__":
    main()
