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
    monkeypatch.delenv("A_X", raising=False)
    monkeypatch.delenv("B_X", raising=False)
    with pytest.raises(SystemExit, match="A_X.*B_X"):
        require_env("A_X", "B_X")


def test_failed_migration_keeps_earlier_ones_committed(db, db_url, tmp_path):
    from psycopg.pq import TransactionStatus

    from radar.common.db import connect, migrate
    (tmp_path / "001_ok.sql").write_text("create table fix_ok (x int)")
    (tmp_path / "002_bad.sql").write_text("select 1/0")
    with pytest.raises(Exception, match="division by zero"):
        migrate(db, tmp_path)
    assert db.info.transaction_status == TransactionStatus.IDLE
    schema = db.execute("select current_schema() as s").fetchone()["s"]
    with connect(db_url, schema) as other:
        assert other.execute("select to_regclass('fix_ok') as t").fetchone()["t"] is not None
        names = {r["name"] for r in other.execute("select name from schema_migrations")}
        assert "001_ok.sql" in names and "002_bad.sql" not in names


def test_migrate_raises_on_missing_or_empty_folder(db, tmp_path):
    from radar.common.db import migrate
    with pytest.raises(FileNotFoundError, match="nope"):
        migrate(db, tmp_path / "nope")
    with pytest.raises(FileNotFoundError, match="no \\*.sql"):
        migrate(db, tmp_path)


def test_default_folder_does_not_depend_on_cwd(db, tmp_path, monkeypatch):
    from radar.common.db import migrate
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError):
        migrate(db, "migrations/scout")       # a cwd-relative path really is missing here
    assert migrate(db) == []                  # the default still finds the repo's migrations
