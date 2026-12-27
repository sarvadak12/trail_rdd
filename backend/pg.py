"""
PostgreSQL connection layer for RoadWatch (used by db.py; nothing else should open connections).

Settings (environment variables, or backend/.env - never the frontend):
  DATABASE_URL                      postgresql+psycopg://user:password@host:5432/roadwatch   (required)
  ROADWATCH_MIGRATION_DATABASE_URL  optional: a role that owns the tables, used only for schema migrations
  ROADWATCH_ENV                     development (default) | production
  ROADWATCH_DB_POOL_SIZE            open connections kept per server process (default 5)
  ROADWATCH_DB_MAX_OVERFLOW         extra connections under load, per process (default 10)
  ROADWATCH_DB_POOL_TIMEOUT         seconds to wait for a free connection (default 15)

SQLAlchemy provides the connection pool and Alembic the migrations; psycopg 3 is the driver. The queries in
db.py / auth.py / deterioration.py stay plain SQL with "?" placeholders, and rows support row["name"], row[0]
and row.keys() exactly as before.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from datetime import timezone

import psycopg
from psycopg.types.datetime import TimestamptzLoader
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import ArgumentError, DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

HERE = os.path.dirname(os.path.abspath(__file__))


class ConfigError(RuntimeError):
    """A setting is missing or unsafe. The message never contains a password."""


class Unavailable(Exception):
    """The database cannot be reached, or it gave up waiting (lock, pool). Safe to retry."""


# ── settings ────────────────────────────────────────────────────────────────

def is_production() -> bool:
    return (os.getenv("ROADWATCH_ENV") or "development").strip().lower() in ("production", "prod")


def _is_private_host(host: str | None) -> bool:
    """This computer, a Unix socket, or a one-word name on a private Docker network (such as "postgres")."""
    return not host or host.startswith("/") or host in ("localhost", "127.0.0.1", "::1") or \
        ("." not in host and ":" not in host)


def database_url(migration: bool = False) -> URL:
    raw = (migration and os.getenv("ROADWATCH_MIGRATION_DATABASE_URL")) or os.getenv("DATABASE_URL") or ""
    if not raw.strip():
        raise ConfigError("DATABASE_URL is not set. Copy backend/.env.example to backend/.env and set it, e.g. "
                          "postgresql+psycopg://username:password@host:5432/roadwatch")
    try:
        url = make_url(raw.strip())
    except (ArgumentError, ValueError):
        raise ConfigError("DATABASE_URL is not a valid address. Special characters in the password must be "
                          "URL-encoded (for example @ becomes %40).") from None
    if url.drivername not in ("postgres", "postgresql", "postgresql+psycopg"):
        raise ConfigError(f"DATABASE_URL must start with postgresql+psycopg:// (it starts with {url.drivername}://).")
    url = url.set(drivername="postgresql+psycopg")
    if not _is_private_host(url.host):
        mode = url.query.get("sslmode")
        if mode is None:
            url = url.update_query_dict({"sslmode": "require"})       # never send data unencrypted over a network
        elif is_production() and mode not in ("require", "verify-ca", "verify-full"):
            raise ConfigError(f"sslmode={mode} is not allowed for a remote database in production. "
                              "Use sslmode=verify-full (recommended) or sslmode=require.")
    return url


def describe() -> str:
    """Where the database is, without the password (for logs)."""
    u = database_url()
    return f"{u.username or '?'}@{u.host or 'local socket'}:{u.port or 5432}/{u.database}"


def _int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name) or default)))
    except ValueError:
        return default


# ── engine (connection pool) ────────────────────────────────────────────────

class _IsoTimestamp(TimestamptzLoader):
    """TIMESTAMPTZ -> the ISO text the API has always returned, e.g. 2026-12-13T10:00:23.120+00:00."""

    def load(self, data):
        t = super().load(data).astimezone(timezone.utc)
        return t.isoformat(timespec="microseconds" if t.microsecond % 1000 else "milliseconds")


_engine: Engine | None = None
_engine_url: URL | None = None
_engine_lock = threading.Lock()


def engine() -> Engine:
    """The pool, created on first use (so each server process has its own)."""
    global _engine, _engine_url
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                url = database_url()
                e = create_engine(
                    url, pool_size=_int("ROADWATCH_DB_POOL_SIZE", 5, 1, 100),
                    max_overflow=_int("ROADWATCH_DB_MAX_OVERFLOW", 10, 0, 100),
                    pool_timeout=_int("ROADWATCH_DB_POOL_TIMEOUT", 15, 1, 120),
                    pool_pre_ping=True,          # a connection dropped by the network is replaced, not used
                    pool_recycle=1800, use_native_hstore=False,
                    connect_args={"connect_timeout": 10, "application_name": "roadwatch", "keepalives_idle": 30,
                                  "options": "-c timezone=UTC -c datestyle=ISO -c lock_timeout=30000"})

                @event.listens_for(e, "connect")
                def _setup(conn, _record):
                    conn.adapters.register_loader("timestamptz", _IsoTimestamp)

                _engine, _engine_url = e, url
    return _engine


def migration_engine() -> Engine:
    """A separate, unpooled engine for Alembic (may use the table-owner role)."""
    from sqlalchemy.pool import NullPool
    return create_engine(database_url(migration=True), poolclass=NullPool,
                         connect_args={"connect_timeout": 10, "application_name": "roadwatch-migrate"})


def dispose() -> None:
    global _engine
    with _engine_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None


# ── rows and connections ────────────────────────────────────────────────────

class Row(tuple):
    """row["name"], row[0], row.keys() and unpacking, like sqlite3.Row."""

    def __getitem__(self, key):
        return tuple.__getitem__(self, self._index[key] if isinstance(key, str) else key)

    def keys(self) -> list[str]:
        return list(self._index)


def _row_factory(cursor):
    index: dict[str, int] = {}
    for i, col in enumerate(cursor.description or ()):
        index.setdefault(col.name, i)
    cls = type("Row", (Row,), {"_index": index})
    return cls


def _clean(value):
    # PostgreSQL text cannot hold NUL characters; a stray one in a form field must not become a server error.
    return value.replace("\x00", "") if isinstance(value, str) and "\x00" in value else value


class Connection:
    """conn.execute(sql, params) with "?" placeholders. Values are always sent separately from the SQL."""

    def __init__(self, raw: psycopg.Connection):
        self.raw = raw

    def execute(self, sql: str, params=()):
        cur = self.raw.cursor(row_factory=_row_factory)
        if params:
            return cur.execute(sql.replace("%", "%%").replace("?", "%s"), [_clean(p) for p in params])
        return cur.execute(sql)


@contextmanager
def connect():
    """One transaction on a pooled connection: committed at the end, rolled back on any error."""
    try:
        pooled = engine().raw_connection()
    except (DBAPIError, psycopg.OperationalError, PoolTimeout) as exc:
        raise Unavailable(str(getattr(exc, "orig", None) or exc)) from exc
    try:
        try:
            yield Connection(pooled.driver_connection)
            pooled.commit()
        except BaseException:
            try:
                pooled.rollback()
            except Exception:
                pooled.invalidate()
            raise
    except psycopg.OperationalError as exc:       # connection lost, lock timeout, deadlock, server shutting down
        raise Unavailable(str(exc)) from exc
    finally:
        pooled.close()


def lock(conn: Connection, name: str) -> None:
    """
    Hold a named lock until this transaction ends, across every server process.
    Needed where code reads, decides, then writes (SQLite allowed only one writer at a time; PostgreSQL does not).
    """
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"roadwatch:{name}",))


# ── schema version (Alembic) ────────────────────────────────────────────────

def _alembic_config():
    from alembic.config import Config
    return Config(os.path.join(HERE, "alembic.ini"))


def revisions() -> tuple[str | None, str]:
    """(revision the database is at, revision this code needs)."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    head = ScriptDirectory.from_config(_alembic_config()).get_current_head()
    try:
        with engine().connect() as c:
            return MigrationContext.configure(c).get_current_revision(), head
    except (DBAPIError, PoolTimeout) as exc:
        raise Unavailable(str(getattr(exc, "orig", None) or exc)) from exc


def upgrade() -> None:
    """Apply pending migrations. Does nothing when the schema is current."""
    from alembic import command
    try:
        command.upgrade(_alembic_config(), "head")
    except DBAPIError as exc:
        if isinstance(exc.orig, psycopg.OperationalError):
            raise Unavailable(str(exc.orig)) from exc
        raise
