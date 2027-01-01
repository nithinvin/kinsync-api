"""Tests for internal.models and the migrations that create its tables."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, delete, insert, inspect, select
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import IntegrityError

from internal.config import get_settings
from internal.database import create_engine
from internal.models import (
    Alert,
    AlertDelivery,
    Base,
    CheckIn,
    Device,
    LastActive,
    Pairing,
    PairingCode,
    Profile,
    UtcDateTime,
    utc_now,
)
from tests.conftest import RunStatement

ALEMBIC_INI = Path(__file__).parent.parent / 'alembic.ini'


async def _prepare_empty_database() -> None:
    """Remove all tables, including the version table of Alembic."""
    engine = create_engine(get_settings())
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.exec_driver_sql('DROP TABLE IF EXISTS alembic_version')
    await engine.dispose()


async def _table_names() -> set[str]:
    """Return the names of all tables except the version table of Alembic."""

    def _inspect(connection: Connection) -> set[str]:
        return set(inspect(connection).get_table_names()) - {'alembic_version'}

    engine = create_engine(get_settings())
    async with engine.connect() as connection:
        names = await connection.run_sync(_inspect)
    await engine.dispose()
    return names


@pytest.mark.usefixtures('database_url')
def test_migrations_match_the_models() -> None:
    """Happy path: upgrading creates exactly the tables of the models; downgrading removes them."""
    asyncio.run(_prepare_empty_database())
    config = Config(ALEMBIC_INI)

    command.upgrade(config, 'head')
    assert asyncio.run(_table_names()) == set(Base.metadata.tables)
    command.check(config)

    command.downgrade(config, 'base')
    assert asyncio.run(_table_names()) == set()


def test_deleting_an_elder_removes_everything_linked(run_statement: RunStatement) -> None:
    """Happy path (FR-7.3): only the caregiver is left after the elder's profile is deleted."""
    elder_id, caregiver_id, alert_id = uuid4(), uuid4(), uuid4()
    now = utc_now()
    for profile_id, role in ((elder_id, 'elder'), (caregiver_id, 'caregiver')):
        run_statement(insert(Profile).values(id=profile_id, role=role, display_name='Name'))
        run_statement(insert(Device).values(profile_id=profile_id, token_hash=str(profile_id)))
    run_statement(insert(PairingCode).values(elder_id=elder_id, code='123456', expires_at=now))
    run_statement(insert(Pairing).values(elder_id=elder_id, caregiver_id=caregiver_id))
    run_statement(insert(CheckIn).values(elder_id=elder_id, sequence=1, next_deadline_at=now))
    run_statement(insert(LastActive).values(elder_id=elder_id, last_active_at=now))
    run_statement(
        insert(Alert).values(
            id=alert_id,
            elder_id=elder_id,
            alert_type='no_activity',
            status='open',
            missed_deadline_at=now,
        )
    )
    run_statement(insert(AlertDelivery).values(alert_id=alert_id, caregiver_id=caregiver_id))

    run_statement(delete(Profile).where(Profile.id == elder_id))

    for table in (PairingCode, Pairing, CheckIn, Alert, AlertDelivery):
        assert run_statement(select(table)) == []
    assert [row.id for row in run_statement(select(Profile.id))] == [caregiver_id]
    assert [row.profile_id for row in run_statement(select(Device.profile_id))] == [caregiver_id]


def test_deleting_a_caregiver_keeps_the_alert(run_statement: RunStatement) -> None:
    """Edge case: an alert stays when the caregiver who resolved it leaves."""
    elder_id, caregiver_id = uuid4(), uuid4()
    for profile_id, role in ((elder_id, 'elder'), (caregiver_id, 'caregiver')):
        run_statement(insert(Profile).values(id=profile_id, role=role, display_name='Name'))
    alert = insert(Alert).values(
        elder_id=elder_id,
        alert_type='no_activity',
        status='resolved',
        missed_deadline_at=utc_now(),
        resolved_by=caregiver_id,
    )
    run_statement(alert)

    run_statement(delete(Profile).where(Profile.id == caregiver_id))

    assert [row.resolved_by for row in run_statement(select(Alert.resolved_by))] == [None]


def test_one_alert_per_missed_deadline(run_statement: RunStatement) -> None:
    """Error path (AC-8): the database refuses a second alert for the same deadline."""
    elder_id = uuid4()
    run_statement(insert(Profile).values(id=elder_id, role='elder', display_name='Amma'))
    alert = insert(Alert).values(
        elder_id=elder_id,
        alert_type='no_activity',
        status='open',
        missed_deadline_at=utc_now(),
    )
    run_statement(alert)

    with pytest.raises(IntegrityError) as error:
        run_statement(alert)

    assert 'no_activity' not in str(error.value), 'values must not appear in error messages'


def test_utc_date_time_normalises_values() -> None:
    """Edge cases: other zones become UTC, missing zones are refused or added, None is kept."""
    column_type = UtcDateTime()
    dialect = sqlite.dialect()
    noon_utc = datetime(2027, 1, 20, 12, 0, tzinfo=UTC)
    noon_in_india = noon_utc.astimezone(timezone(timedelta(hours=5, minutes=30)))

    assert column_type.process_bind_param(noon_in_india, dialect) == noon_utc
    assert column_type.process_bind_param(None, dialect) is None
    assert column_type.process_result_value(noon_utc.replace(tzinfo=None), dialect) == noon_utc
    assert column_type.process_result_value(noon_in_india, dialect) == noon_utc
    assert column_type.process_result_value(None, dialect) is None
    with pytest.raises(ValueError, match='time zone'):
        column_type.process_bind_param(noon_utc.replace(tzinfo=None), dialect)
