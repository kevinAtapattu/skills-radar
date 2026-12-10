import os
import uuid

import psycopg
import pytest

from radar.common.db import connect, migrate


@pytest.fixture
def db_url():
    return os.environ.get("TEST_DATABASE_URL", "postgresql://radar:radar@localhost:5440/radar")  # pragma: allowlist secret


@pytest.fixture
def db(db_url):
    """A connection in a fresh, migrated schema `t_<uuid8>`, dropped after the test.

    Skips the test when the test Postgres (see compose.yaml) is unreachable.
    """
    schema = f"t_{uuid.uuid4().hex[:8]}"
    try:
        con = connect(db_url, schema)
    except psycopg.OperationalError as e:
        pytest.skip(f"test Postgres unreachable ({db_url}); run `docker compose up -d postgres`: {e}")
    try:
        migrate(con)
        yield con
    finally:
        con.rollback()
        con.execute(f'drop schema if exists "{schema}" cascade')
        con.commit()
        con.close()
