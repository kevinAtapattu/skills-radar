import sqlite3

import pandas as pd
import pytest

from radar.reach.ingest import combine, instagram_posts, linkedin_posts


def test_instagram_uses_latest_snapshot():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        create table posts (media_id, posted_at, media_type, permalink, caption);
        create table metrics (media_id, snapshot_date, metric, value);
        insert into posts values ('1', '2026-01-05T10:00:00+0000', 'VIDEO', 'u1', 'hi #ai');
        insert into metrics values
            ('1', '2026-01-10', 'reach', 50), ('1', '2026-02-01', 'reach', 80),
            ('1', '2026-02-01', 'saved', 3);
    """)
    row = instagram_posts(con).iloc[0]
    assert (row.format, row.reach, row.saves, row.snapshot_date) == ("reel", 80, 3, "2026-02-01")
    assert pd.isna(row.follows)


def test_linkedin_parses_id_date_and_drops_names():
    sheet = pd.DataFrame({
        "Post link": ["https://www.linkedin.com/feed/update/urn:li:activity:123"],
        "Created date": ["11/09/2026"],
        "Content Type": [None],
        "Post title": ["text"],
        "Posted by": ["Someone"],
        "Impressions": [200], "Likes": [4], "Comments": [1], "Reposts": [0], "Follows": [2],
    })
    row = combine(linkedin_posts(sheet)).iloc[0]
    assert (row.post_id, row.posted_at, row.format, row.reach) == ("123", "2026-11-09", "unknown", 200)
    assert "Posted by" not in row.index


def test_combine_rejects_duplicates():
    post = pd.DataFrame({"platform": ["instagram"], "post_id": ["1"], "format": ["reel"]})
    with pytest.raises(AssertionError, match="duplicate"):
        combine(post, post)
