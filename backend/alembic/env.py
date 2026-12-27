"""Alembic entry point. Run from backend/ with:  python db.py migrate   (or: alembic upgrade head)"""

from alembic import context
from sqlalchemy import text

import envfile

envfile.load()
import pg  # noqa: E402  (after the settings are loaded)


def run_online() -> None:
    engine = pg.migration_engine()
    with engine.connect() as conn:
        with conn.begin():
            # Two servers starting at once must not apply the same migration twice.
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('roadwatch:alembic', 0))"))
            context.configure(connection=conn, target_metadata=None)
            with context.begin_transaction():
                context.run_migrations()
    engine.dispose()


def run_offline() -> None:
    """alembic upgrade head --sql : print the SQL instead of running it."""
    context.configure(url=pg.database_url(migration=True), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


run_offline() if context.is_offline_mode() else run_online()
