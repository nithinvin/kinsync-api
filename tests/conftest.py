"""Shared fixtures: an app with an empty database, and helpers to call it.

Tests use a temporary SQLite file. Set TEST_DATABASE_URL to run them against PostgreSQL instead;
its tables are dropped, so the database name must end with ``_test``.
"""

import asyncio
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Executable, event, make_url
from sqlalchemy.engine import Engine, Row

from internal.config import Settings, get_settings
from internal.database import create_engine
from internal.models import Base
from main import create_app

Register = Callable[..., dict[str, str]]
RunStatement = Callable[[Executable], list[Row[Any]]]


@event.listens_for(Engine, 'connect')
def _enforce_sqlite_foreign_keys(connection: Any, *_args: object) -> None:
    """SQLite ignores foreign keys unless each connection asks for them."""
    if 'sqlite' in type(connection).__module__:
        cursor = connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()


async def _recreate_tables() -> None:
    """Drop and create all tables in the database from the settings."""
    engine = create_engine(get_settings())
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def _run_statement(statement: Executable) -> list[Row[Any]]:
    """Run one statement in its own transaction and return its rows."""
    engine = create_engine(get_settings())
    async with engine.begin() as connection:
        result = await connection.execute(statement)
        rows = list(result) if result.returns_rows else []
    await engine.dispose()
    return rows


@pytest.fixture(name='database_url')
def fixture_database_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Point the settings at an empty database without tables."""
    url = os.environ.get('TEST_DATABASE_URL', f'sqlite+aiosqlite:///{tmp_path}/kinsync_test')
    if not (make_url(url).database or '').endswith('_test'):
        pytest.exit('TEST_DATABASE_URL must name a database that ends with _test')
    monkeypatch.setenv('DATABASE_URL', url)
    # A developer's real push key must never be used by a test.
    monkeypatch.delenv('FCM_CREDENTIALS_FILE', raising=False)
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    return url


@pytest.fixture(name='app')
def fixture_app(database_url: str) -> FastAPI:
    """An app whose database has all tables and no rows."""
    assert database_url
    asyncio.run(_recreate_tables())
    return create_app()


@pytest.fixture(name='client')
def fixture_client(app: FastAPI) -> Iterator[TestClient]:
    """A client for the running app."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(name='run_statement')
def fixture_run_statement(app: FastAPI) -> RunStatement:
    """Run a statement directly in the app's database."""
    assert app
    return lambda statement: asyncio.run(_run_statement(statement))


@pytest.fixture(name='register')
def fixture_register(app: FastAPI, client: TestClient) -> Register:
    """Register a profile and return its request headers; the rate limit is switched off."""
    app.state.rate_limits.registrations.acquire = lambda _key: None

    def _register(role: str, display_name: str = 'Amma') -> dict[str, str]:
        response = client.post(
            '/devices/register', json={'role': role, 'display_name': display_name}
        )
        assert response.status_code == 201
        return {'Authorization': f'Bearer {response.json()["token"]}'}

    return _register


def pair(client: TestClient, elder: dict[str, str], caregiver: dict[str, str]) -> None:
    """Link the two profiles."""
    code = client.post('/pair', headers=elder).json()['code']
    response = client.post('/pair/redeem', headers=caregiver, json={'code': code})
    assert response.status_code == 200
