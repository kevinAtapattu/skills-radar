import pytest


def test_migrate_is_idempotent(db):
    from radar.common.db import migrate
    assert migrate(db) == []          # fixture already migrated
    tables = {r["table_name"] for r in db.execute(
        "select table_name from information_schema.tables where table_schema = current_schema()")}
    assert {"runs", "raw_items", "item_activity", "topics", "item_topics", "topic_signals",
            "topic_scores", "briefs", "sends", "schema_migrations"} <= tables


def test_require_env_lists_all_missing(monkeypatch):
    from radar.common.config import require_env
    monkeypatch.delenv("A_X", raising=False); monkeypatch.delenv("B_X", raising=False)
    with pytest.raises(SystemExit, match="A_X.*B_X"):
        require_env("A_X", "B_X")
