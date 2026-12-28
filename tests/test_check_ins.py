"""Tests for internal.check_ins."""

import asyncio
import os
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from internal import check_ins
from internal.models import Alert, CheckIn, Profile, utc_now
from tests.conftest import Register, RunStatement

Headers = dict[str, str]

needs_postgresql = pytest.mark.skipif(
    not os.environ.get('TEST_DATABASE_URL', '').startswith('postgresql'),
    reason='SQLite has no row locks',
)


def _body(sequence: object, deadline: datetime) -> dict[str, object]:
    """Build a heartbeat body."""
    return {'sequence': sequence, 'next_deadline_at': deadline.isoformat()}


def _send(
    client: TestClient, elder: Headers, sequence: object, deadline: datetime
) -> httpx.Response:
    """Send a heartbeat."""
    response: httpx.Response = client.post(
        '/heartbeat', headers=elder, json=_body(sequence, deadline)
    )
    return response


def _stored(run_statement: RunStatement) -> list[tuple[int, datetime]]:
    """Return sequence and deadline of every stored check-in."""
    rows = run_statement(select(CheckIn.sequence, CheckIn.next_deadline_at))
    return [(row.sequence, row.next_deadline_at) for row in rows]


def _add_alert(run_statement: RunStatement, **values: object) -> None:
    """Store an open alert for the only elder."""
    elder_id: UUID = run_statement(select(Profile.id).where(Profile.role == 'elder'))[0].id
    alert = {
        'elder_id': elder_id,
        'alert_type': 'no_activity',
        'status': 'open',
        'missed_deadline_at': utc_now(),
    }
    run_statement(insert(Alert).values(**(alert | values)))


def test_heartbeat_replaces_the_deadline(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Happy path: only the latest deadline is kept."""
    elder = register('elder')
    first = utc_now() + timedelta(hours=20)
    second = utc_now() + timedelta(hours=44)

    response = _send(client, elder, 1, first)
    assert response.status_code == 204
    assert response.content == b''
    assert _stored(run_statement) == [(1, first)]

    assert _send(client, elder, 2, second).status_code == 204
    assert _stored(run_statement) == [(2, second)]


@pytest.mark.parametrize('late_sequence', [4, 5])
def test_late_or_repeated_heartbeat_is_ignored(
    client: TestClient, register: Register, run_statement: RunStatement, late_sequence: int
) -> None:
    """Edge case: an old or repeated sequence gets 204 and changes nothing."""
    elder = register('elder')
    deadline = utc_now() + timedelta(hours=20)
    _send(client, elder, 5, deadline)
    _add_alert(run_statement)

    response = _send(client, elder, late_sequence, deadline + timedelta(hours=1))

    assert response.status_code == 204
    assert _stored(run_statement) == [(5, deadline)]
    assert run_statement(select(Alert.activity_resumed_at))[0].activity_resumed_at is None


def test_each_elder_has_an_own_deadline(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Edge case: sequences of different elders are independent."""
    deadline = utc_now() + timedelta(hours=20)

    _send(client, register('elder', 'Amma'), 9, deadline)
    _send(client, register('elder', 'Appa'), 1, deadline)

    assert sorted(_stored(run_statement)) == [(1, deadline), (9, deadline)]


def test_deadline_limits(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: exactly now is too early, exactly 72 hours is still accepted."""
    now = utc_now()
    monkeypatch.setattr(check_ins, 'utc_now', lambda: now)
    elder = register('elder')

    assert _send(client, elder, 1, now).status_code == 422
    assert _send(client, elder, 1, now + timedelta(seconds=1)).status_code == 204
    assert _send(client, elder, 2, now + timedelta(hours=72)).status_code == 204
    assert _send(client, elder, 3, now + timedelta(hours=72, seconds=1)).status_code == 422


@pytest.mark.parametrize(
    'changes',
    [
        {'sequence': 0},
        {'sequence': -1},
        {'sequence': 2**63},
        {'sequence': '1'},
        {'sequence': True},
        {'sequence': None},
        {'next_deadline_at': 'tomorrow'},
        {'next_deadline_at': '2027-01-20T03:15:00'},
        {'next_deadline_at': '0001-01-01T00:00:00+14:00'},
        {'next_deadline_at': '9999-12-31T23:59:59-14:00'},
        {'next_deadline_at': None},
        {'unlock_times': ['07:15']},
    ],
)
def test_heartbeat_rejects_invalid_input(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    changes: dict[str, object],
) -> None:
    """Malformed input: bad values and unknown fields such as raw data get 422."""
    body = _body(1, utc_now() + timedelta(hours=20)) | changes

    response = client.post('/heartbeat', headers=register('elder'), json=body)

    assert response.status_code == 422
    assert not _stored(run_statement)


def test_only_an_elder_may_send_a_heartbeat(client: TestClient, register: Register) -> None:
    """Error path: a caregiver gets 403, an unknown token 401."""
    deadline = utc_now() + timedelta(hours=20)

    assert _send(client, register('caregiver'), 1, deadline).status_code == 403
    assert _send(client, {'Authorization': 'Bearer unknown'}, 1, deadline).status_code == 401


def test_heartbeat_marks_open_alerts_as_resumed(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """FR-4.6: the alert notes the first new activity and stays open."""
    elder = register('elder')
    _add_alert(run_statement)

    _send(client, elder, 1, utc_now() + timedelta(hours=20))

    alert = run_statement(select(Alert.status, Alert.activity_resumed_at, Alert.resolved_at))[0]
    assert alert.status == 'open'
    assert alert.resolved_at is None
    assert alert.activity_resumed_at is not None

    earlier = utc_now() - timedelta(hours=1)
    run_statement(update(Alert).values(activity_resumed_at=earlier))
    _send(client, elder, 2, utc_now() + timedelta(hours=20))
    assert run_statement(select(Alert.activity_resumed_at))[0].activity_resumed_at == earlier


def test_heartbeat_leaves_resolved_alerts_alone(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Edge case: a resolved alert is not changed any more."""
    elder = register('elder')
    _add_alert(run_statement, status='resolved', resolved_at=utc_now())

    _send(client, elder, 1, utc_now() + timedelta(hours=20))

    assert run_statement(select(Alert.activity_resumed_at))[0].activity_resumed_at is None


def test_heartbeat_of_a_profile_deleted_meanwhile(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Error path: the profile is deleted between the token check and the lock."""

    async def _no_profile(*_args: object) -> None:
        return None

    monkeypatch.setattr(check_ins, 'lock_profile', _no_profile)

    response = _send(client, register('elder'), 1, utc_now() + timedelta(hours=20))

    assert response.status_code == 401


@needs_postgresql
def test_simultaneous_heartbeats_keep_the_newest(
    app: FastAPI, register: Register, run_statement: RunStatement
) -> None:
    """Edge case: ten heartbeats at once, in any order, leave the highest sequence."""
    elder = register('elder')
    start = utc_now() + timedelta(hours=20)

    async def _send_all() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url='http://test') as async_client,
        ):
            responses = await asyncio.gather(
                *(
                    async_client.post(
                        '/heartbeat',
                        headers=elder,
                        json=_body(sequence, start + timedelta(minutes=sequence)),
                    )
                    for sequence in (3, 10, 1, 7, 5, 9, 2, 8, 6, 4)
                )
            )
        return [response.status_code for response in responses]

    assert asyncio.run(_send_all()) == [204] * 10
    assert _stored(run_statement) == [(10, start + timedelta(minutes=10))]
