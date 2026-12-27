"""Alembic environment: runs migrations against the database from the service settings."""

import asyncio

from alembic import context
from sqlalchemy import Connection

from internal.config import get_settings
from internal.database import create_engine
from internal.logging_config import configure_logging
from internal.models import Base


def _run_migrations(connection: Connection) -> None:
    """Run the requested migrations in one transaction."""
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _migrate() -> None:
    """Connect to the configured database and migrate it."""
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise SystemExit('Offline mode is not supported; run the migration against a database')
asyncio.run(_migrate())
