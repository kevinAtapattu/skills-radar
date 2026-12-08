"""Load the LinkedIn and Instagram exports into one `posts` table in data/radar.db."""
import sqlite3
from pathlib import Path

import pandas as pd

RAW = Path("data/raw")
DB = Path("data/radar.db")
COLUMNS = [
    "platform", "post_id", "url", "posted_at", "format", "text",
    "reach", "likes", "comments", "shares", "saves", "follows",
    "profile_visits", "avg_watch_time_ms", "snapshot_date",
]
IG_FORMATS = {"VIDEO": "reel", "CAROUSEL_ALBUM": "carousel", "IMAGE": "image"}
IG_METRICS = ["reach", "likes", "comments", "shares", "saved", "follows",
              "profile_visits", "ig_reels_avg_watch_time"]


def instagram_posts(con):
    posts = pd.read_sql("select media_id, posted_at, media_type, permalink, caption from posts", con)
    m = pd.read_sql("select media_id, snapshot_date, metric, value from metrics", con)
    m = m[m.snapshot_date == m.groupby("media_id").snapshot_date.transform("max")]
    wide = m.pivot(index="media_id", columns="metric", values="value").reindex(columns=IG_METRICS)
    df = posts.join(wide, on="media_id").join(m.groupby("media_id").snapshot_date.first(), on="media_id")
    return pd.DataFrame({
        "platform": "instagram",
        "post_id": df.media_id,
        "url": df.permalink,
        "posted_at": df.posted_at,
        "format": df.media_type.map(IG_FORMATS),
        "text": df.caption,
        "reach": df.reach,
        "likes": df.likes,
        "comments": df.comments,
        "shares": df.shares,
        "saves": df.saved,
        "follows": df.follows,
        "profile_visits": df.profile_visits,
        "avg_watch_time_ms": df.ig_reels_avg_watch_time,
        "snapshot_date": df.snapshot_date,
    })


def linkedin_posts(sheet):
    # LinkedIn has no reach; impressions is the closest number, so it goes in `reach`.
    # "Posted by" (employee names) is left out on purpose.
    return pd.DataFrame({
        "platform": "linkedin",
        "post_id": sheet["Post link"].str.extract(r"activity:(\d+)")[0],
        "url": sheet["Post link"],
        "posted_at": pd.to_datetime(sheet["Created date"], format="%m/%d/%Y").dt.strftime("%Y-%m-%d"),
        "format": sheet["Content Type"].str.lower().fillna("unknown"),
        "text": sheet["Post title"],
        "reach": sheet["Impressions"],
        "likes": sheet["Likes"],
        "comments": sheet["Comments"],
        "shares": sheet["Reposts"],
        "follows": sheet["Follows"],
    })


def combine(*frames):
    posts = pd.concat(frames, ignore_index=True).reindex(columns=COLUMNS)
    assert posts.post_id.notna().all(), "post without an id"
    assert not posts.duplicated(["platform", "post_id"]).any(), "duplicate post"
    assert posts.format.notna().all(), "unknown post format"
    return posts


def main():
    with sqlite3.connect(f"file:{RAW / 'ig_analytics.db'}?mode=ro", uri=True) as ig:
        instagram = instagram_posts(ig)
    linkedin = linkedin_posts(pd.read_excel(RAW / "past_year_data_linkedin.xls", sheet_name="All posts", header=1))
    posts = combine(instagram, linkedin)
    with sqlite3.connect(DB) as con:
        posts.to_sql("posts", con, if_exists="replace", index=False)
    print(posts.groupby("platform").agg(
        posts=("post_id", "size"),
        first=("posted_at", "min"),
        last=("posted_at", "max"),
        missing_reach=("reach", lambda s: s.isna().sum()),
    ).to_string())
    print(f"Wrote {len(posts)} posts to {DB}")


if __name__ == "__main__":
    main()
