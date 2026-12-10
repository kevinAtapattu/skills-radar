import os
import uuid
from pathlib import Path

import psycopg
import pytest

from radar.common.db import connect, migrate

MIGRATIONS = Path(__file__).parent.parent / "migrations" / "scout"


@pytest.fixture
def db():
    """A connection in a fresh, migrated schema `t_<uuid8>`, dropped after the test.

    Skips the test when the test Postgres (see compose.yaml) is unreachable.
    """
    url = os.environ.get("TEST_DATABASE_URL", "postgresql://radar:radar@localhost:5440/radar")
    schema = f"t_{uuid.uuid4().hex[:8]}"
    try:
        con = connect(url, schema)
    except psycopg.OperationalError as e:
        pytest.skip(f"test Postgres unreachable ({url}); run `docker compose up -d postgres`: {e}")
    try:
        migrate(con, MIGRATIONS)
        yield con
    finally:
        con.rollback()
        con.execute(f'drop schema if exists "{schema}" cascade')
        con.commit()
        con.close()
