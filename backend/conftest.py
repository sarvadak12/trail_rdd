"""
The tests run on a real PostgreSQL server, in a new database that is dropped afterwards.

Set ROADWATCH_TEST_DATABASE_URL to a server and a role that may create databases, for example
    postgresql+psycopg://postgres:password@localhost:5432/postgres
DATABASE_URL is deliberately not used here, so the tests can never touch real data.
"""

import atexit
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ADMIN_URL = os.environ.get("ROADWATCH_TEST_DATABASE_URL")
if not ADMIN_URL:
    pytest.exit("Set ROADWATCH_TEST_DATABASE_URL to run the tests (see backend/conftest.py).", returncode=2)

import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

_url = make_url(ADMIN_URL)
_dsn = _url.set(drivername="postgresql").render_as_string(hide_password=False)


def create_database() -> str:
    """A new, empty database on the test server. Returns its DATABASE_URL."""
    name = f"roadwatch_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    atexit.register(drop_database, name)
    return _url.set(drivername="postgresql+psycopg", database=name).render_as_string(hide_password=False)


def drop_database(name: str) -> None:
    with psycopg.connect(_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


for _name in ("ROADWATCH_MIGRATION_DATABASE_URL", "ROADWATCH_ENV"):
    os.environ.pop(_name, None)
os.environ["DATABASE_URL"] = create_database()

import pg  # noqa: E402

pg.upgrade()
