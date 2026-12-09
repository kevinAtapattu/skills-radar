"""Plain reach and engagement stats per post feature and LLM tag, written to the reach_stats table in data/radar.db."""
import sqlite3
from math import inf

import pandas as pd

from radar.reach.ingest import DB
from radar.reach.tag import TAGS

MIN_N = 10
MIN_AGE_DAYS = 7
TZ = "America/Toronto"
FEATURES = ["format", "weekday", "time_of_day", "caption_length", "hashtag_count", "hashtag", *TAGS]
ENGAGEMENT = ["shares", "saves", "comments"]
# Instagram reach before 2025 is undercounted in the export (likes run at 42%+ of reach vs 4-6% later).
IG_REACH_RELIABLE_FROM = "2025"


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
        "hashtag_count": pd.cut(text.str.count(r"#\w+"), [0, 5, 8, 11, inf], right=False,
                                labels=["0-4", "5-7", "8-10", "11+"]),
        "hashtag": text.str.lower().str.findall(r"#\w+").map(lambda tags: sorted(set(tags))),
        **posts.reindex(columns=list(TAGS)),
    })


def reach_stats(posts):
    # Lifetime metrics: posts younger than a week haven't collected their reach yet.
    # shortcut: LinkedIn has no snapshot date, so its newest posts stay in; ask marketing for the export date.
    age = pd.to_datetime(posts.snapshot_date) - pd.to_datetime(posts.posted_at.str[:10])
    bad_reach = (posts.likes > posts.reach) | ((posts.platform == "instagram") & (posts.posted_at < IG_REACH_RELIABLE_FROM))
    posts = posts[~(age < pd.Timedelta(days=MIN_AGE_DAYS)) & ~bad_reach]
    # The account changes year to year, so each post is compared to its own platform-year median.
    year_median = posts.groupby([posts.platform, posts.posted_at.str[:4]]).reach.transform("median")
    f = features(posts).assign(relative=posts.reach / year_median,
                               **posts[["platform", "reach", *ENGAGEMENT]])
    groups = []
    for feature in FEATURES:
        d = f.explode(feature) if feature == "hashtag" else f
        g = (d.groupby(["platform", feature], observed=True)
             .agg(n=("reach", "size"), median_reach=("reach", "median"),
                  relative_reach=("relative", "median"), reach_sum=("reach", "sum"),
                  **{m: (m, lambda s: s.sum(min_count=1)) for m in ENGAGEMENT})
             .reset_index()
             .rename(columns={feature: "group"})
             .assign(feature=feature, group=lambda x: x.group.astype(str)))
        groups.append(g)
    out = pd.concat(groups, ignore_index=True)
    for m in ENGAGEMENT:
        out[f"{m}_per_1k"] = (1000 * out[m] / out.reach_sum).round(1)
    out["relative_reach"] = out.relative_reach.round(2)
    out["low_confidence"] = out.n < MIN_N
    return out[["platform", "feature", "group", "n", "median_reach", "relative_reach",
                *[f"{m}_per_1k" for m in ENGAGEMENT], "low_confidence"]]


def main():
    with sqlite3.connect(DB) as con:
        stats = reach_stats(pd.read_sql("select * from posts left join post_tags using (platform, post_id)", con))
        stats.to_sql("reach_stats", con, if_exists="replace", index=False)
    print("reach: 1.0x = a typical post that year on that platform. per 1k = per 1,000 people reached. "
          "* = fewer than 10 posts.\n")
    for (platform, feature), g in stats.groupby(["platform", "feature"], sort=False):
        if feature == "hashtag":
            g = g[~g.low_confidence]
        print(f"{platform} / {feature}")
        print(f"  {'':<24} {'reach':>6} {'shares':>7} {'saves':>6} {'comm.':>6}   n")
        for r in g.sort_values("relative_reach", ascending=False).head(12).itertuples():
            flag = " *" if r.low_confidence else ""
            print(f"  {r.group:<24} {r.relative_reach:>5}x {r.shares_per_1k:>7} {r.saves_per_1k:>6} "
                  f"{r.comments_per_1k:>6}   {r.n}{flag}")
        print()


if __name__ == "__main__":
    main()
