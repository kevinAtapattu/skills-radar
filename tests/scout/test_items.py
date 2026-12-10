from datetime import date, datetime, timezone

import pytest

from radar.scout.items import RawItem, author_hash, normalize_url, save_items
from radar.scout.runs import source_done, start_run


def test_normalize_url_strips_tracking():
    assert normalize_url("https://www.Example.com/a/?utm_source=x#top") == "https://example.com/a"
    assert normalize_url("https://example.com/a?id=3&utm_medium=y") == "https://example.com/a?id=3"
    assert normalize_url(None) is None


def test_author_hash_is_salted_and_requires_salt(monkeypatch):
    monkeypatch.delenv("AUTHOR_SALT", raising=False)
    with pytest.raises(SystemExit, match="AUTHOR_SALT"):
        author_hash("hn", "pg")
    monkeypatch.setenv("AUTHOR_SALT", "s1")
    first = author_hash("hn", "pg")
    assert len(first) == 16 and first != author_hash("github", "pg")
    monkeypatch.setenv("AUTHOR_SALT", "s2")
    assert author_hash("hn", "pg") != first
    assert author_hash("hn", None) is None


def _item(source, external_id, url, points):
    return RawItem(source=source, external_id=external_id, url=url, title="LangGraph 1.0",
                   text="", created_at=datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
                   metrics={"points": points}, author_hash=None)


def test_save_items_dedups_by_id_not_url(db):
    run_id = start_run(db, date(2026, 12, 9), "live")
    counts = [
        save_items(db, run_id, [_item("hn", "1", "https://www.example.com/post/", 10)]),
        save_items(db, run_id, [_item("hn", "1", "https://www.example.com/post/", 25)]),
    ]
    assert counts == [1, 0]
    # The same URL from another source, or an HN repost, is its own row.
    assert save_items(db, run_id, [_item("ghsa", "GHSA-x", "https://example.com/post", 0),
                                   _item("hn", "2", "https://example.com/post", 3)]) == 2
    rows = db.execute("select source, external_id, url_norm, metrics from raw_items"
                      " order by item_id").fetchall()
    assert [(r["source"], r["external_id"]) for r in rows] == [("hn", "1"), ("ghsa", "GHSA-x"),
                                                              ("hn", "2")]
    assert {r["url_norm"] for r in rows} == {"https://example.com/post"}
    assert rows[0]["metrics"]["points"] == 25


def test_source_done_true_only_when_all_done(db):
    run_id = start_run(db, date(2026, 12, 9), "live")
    expected = {"hn", "ghsa"}
    assert source_done(db, run_id, "hn", expected) is False
    assert source_done(db, run_id, "ghsa", expected) is True
    assert source_done(db, run_id, "ghsa", expected) is True
    done = db.execute("select sources_done from runs where run_id = %s", (run_id,)).fetchone()
    assert sorted(done["sources_done"]) == ["ghsa", "hn"]
