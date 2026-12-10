from datetime import date, datetime, time, timedelta, timezone

from radar.scout.items import RawItem, save_activity, save_items
from radar.scout.runs import start_run
from radar.scout.signals import compute_signals

AS_OF = date(2026, 12, 9)


def _at(day: date, hour: int = 12) -> datetime:
    return datetime.combine(day, time(hour), timezone.utc)


def _topic(db, name, kind="course"):
    return db.execute(
        "insert into topics (name, canonical_name, kind, topic_type, first_seen)"
        " values (%s, lower(%s), %s, 'framework_tool', %s) returning topic_id",
        (name, name, kind, AS_OF)).fetchone()["topic_id"]


def _item(db, run_id, topic_id, ext, created, *, source="hn", author=None, comments=()):
    """Store an item in `topic_id` (None = non-tech) with `(day, n)` comment activity."""
    save_items(db, run_id, [RawItem(source=source, external_id=ext, url=None, title=ext,
                                    text="", created_at=created, metrics={},
                                    author_hash=author)])
    save_activity(db, [(source, ext, day, n) for day, n in comments])
    item_id = db.execute("select item_id from raw_items where source = %s and external_id = %s",
                         (source, ext)).fetchone()["item_id"]
    db.execute("insert into item_topics values (%s, %s)", (item_id, topic_id))
    db.commit()
    return item_id


def _signals(db):
    return {(r["topic_id"], r["day"], r["source"]): (r["mentions"], r["authors"])
            for r in db.execute("select * from topic_signals")}


def test_mentions_count_items_and_comments_by_own_day(db):
    run_id = start_run(db, AS_OF, "live")
    jev = _topic(db, "Jev")
    _item(db, run_id, jev, "a", _at(AS_OF - timedelta(days=1)), author="a1",
          comments=[(AS_OF - timedelta(days=1), 5), (AS_OF, 3)])
    _item(db, run_id, jev, "b", _at(AS_OF - timedelta(days=10)), author="a2",
          comments=[(AS_OF, 2)])
    _item(db, run_id, jev, "c", _at(AS_OF), source="github", author="a3")
    _item(db, run_id, jev, "d", _at(AS_OF), author=None)
    _item(db, run_id, None, "not-tech", _at(AS_OF), author="a4", comments=[(AS_OF, 50)])
    old = _topic(db, "Old")  # no item in days 0-2
    _item(db, run_id, old, "e", _at(AS_OF - timedelta(days=3)), author="a5")
    sec = _topic(db, "xz backdoor", kind="security")
    _item(db, run_id, sec, "f", _at(AS_OF), author="a6")

    assert compute_signals(db, run_id, AS_OF) == 1

    s = _signals(db)
    assert {k[0] for k in s} == {jev}
    days = {k[1] for k in s}
    assert days == {AS_OF - timedelta(days=d) for d in range(31)}
    assert len(s) == 31 * 2  # every day for each of the topic's sources (hn, github)
    assert s[(jev, AS_OF - timedelta(days=1), "hn")] == (1 + 5, 1)
    assert s[(jev, AS_OF, "hn")] == (1 + 3 + 2, 0)  # item d has no author hash
    assert s[(jev, AS_OF - timedelta(days=10), "hn")] == (1, 1)
    assert s[(jev, AS_OF, "github")] == (1, 1)
    assert s[(jev, AS_OF - timedelta(days=2), "hn")] == (0, 0)
    assert sum(m for m, _ in s.values()) == 6 + 6 + 1 + 1


def test_item_day_is_its_utc_day(db):
    run_id = start_run(db, AS_OF, "live")
    jev = _topic(db, "Jev")
    toronto = timezone(timedelta(hours=-5))
    # 21:00 in Toronto on Dec 8 is 02:00 UTC on Dec 9.
    _item(db, run_id, jev, "a", datetime(2026, 12, 8, 21, tzinfo=toronto), author="a1")
    compute_signals(db, run_id, AS_OF)
    s = _signals(db)
    assert s[(jev, AS_OF, "hn")] == (1, 1)
    assert s[(jev, AS_OF - timedelta(days=1), "hn")] == (0, 0)


def test_rows_after_as_of_are_ignored(db):
    run_id = start_run(db, AS_OF, "live")
    jev = _topic(db, "Jev")
    _item(db, run_id, jev, "a", _at(AS_OF), author="a1", comments=[(AS_OF, 4)])
    _item(db, run_id, jev, "b", _at(AS_OF - timedelta(days=5)), author="a2")
    compute_signals(db, run_id, AS_OF)
    before = _signals(db)

    tomorrow = AS_OF + timedelta(days=1)
    _item(db, run_id, jev, "late", _at(tomorrow, 0), author="a9", comments=[(tomorrow, 7)])
    save_activity(db, [("hn", "a", tomorrow, 30), ("hn", "b", tomorrow, 30)])
    db.commit()
    assert compute_signals(db, run_id, AS_OF) == 1
    assert _signals(db) == before


def test_a_topic_whose_only_recent_item_is_after_as_of_gets_no_signals(db):
    run_id = start_run(db, AS_OF, "live")
    jev = _topic(db, "Jev")
    _item(db, run_id, jev, "late", _at(AS_OF + timedelta(days=1)), author="a1")
    assert compute_signals(db, run_id, AS_OF) == 0
    assert _signals(db) == {}


def test_recompute_replaces_rows(db):
    run_id = start_run(db, AS_OF, "live")
    jev = _topic(db, "Jev")
    _item(db, run_id, jev, "a", _at(AS_OF), author="a1")
    compute_signals(db, run_id, AS_OF)
    _item(db, run_id, jev, "b", _at(AS_OF), author="a2")
    assert compute_signals(db, run_id, AS_OF) == 1
    assert _signals(db)[(jev, AS_OF, "hn")] == (2, 2)
