"""Daily mention counts per course topic and source (`topic_signals`).

Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.5 (inputs). A mention is an item
created that UTC day, or one comment that day on one of the topic's items. Nothing dated after
`as_of` is read, so a backtest sees only what was known that day.
"""
from datetime import date, datetime, time, timedelta, timezone

# Course topics with an item created in days 0-2 (as_of - 2 .. as_of).
_ACTIVE = """
select distinct it.topic_id
from item_topics it
join topics t using (topic_id)
join raw_items r using (item_id)
where t.kind = 'course' and r.created_at >= %(recent)s and r.created_at < %(end)s
"""

# One row per (topic, day in the window, source the topic has items from), zero-filled.
_WRITE = """
with items as (
    select it.topic_id, r.item_id, r.source, r.author_hash,
           (r.created_at at time zone 'UTC')::date as day
    from item_topics it
    join raw_items r using (item_id)
    where it.topic_id = any(%(topics)s) and r.created_at < %(end)s
),
grid as (
    select s.topic_id, s.source, d::date as day
    from (select distinct topic_id, source from items) s
    cross join generate_series(%(start)s::date, %(as_of)s::date, interval '1 day') d
),
created as (
    select topic_id, source, day, count(*) as n, count(distinct author_hash) as authors
    from items
    where day between %(start)s and %(as_of)s
    group by topic_id, source, day
),
commented as (
    select i.topic_id, i.source, a.day, sum(a.comments) as n
    from items i
    join item_activity a using (item_id)
    where a.day between %(start)s and %(as_of)s
    group by i.topic_id, i.source, a.day
)
insert into topic_signals (topic_id, day, source, mentions, authors)
select g.topic_id, g.day, g.source,
       (coalesce(c.n, 0) + coalesce(m.n, 0))::int,
       coalesce(c.authors, 0)::int
from grid g
left join created c using (topic_id, source, day)
left join commented m using (topic_id, source, day)
"""


def compute_signals(con, run_id: int, as_of: date, days: int = 31) -> int:
    """Write `topic_signals` for `[as_of - days + 1, as_of]` and return how many topics got rows.

    Covers every course topic with an item created in days 0-2. Each (day, source) row has
    `mentions` = the topic's items created that UTC day + comments that day on its items, and
    `authors` = distinct non-null `author_hash` among that day's items. The topics' earlier
    rows in the window are replaced, so a re-run for the same `as_of` gives the same rows.
    `run_id` is unused; it keeps the stage signature `f(con, run_id, as_of)`. Commits.
    """
    end = datetime.combine(as_of + timedelta(days=1), time(), timezone.utc)
    recent = end - timedelta(days=3)
    start = as_of - timedelta(days=days - 1)
    topics = [r["topic_id"] for r in con.execute(_ACTIVE, {"recent": recent, "end": end})]
    con.execute("delete from topic_signals where topic_id = any(%s) and day between %s and %s",
                (topics, start, as_of))
    con.execute(_WRITE, {"topics": topics, "start": start, "as_of": as_of, "end": end})
    con.commit()
    return len(topics)
