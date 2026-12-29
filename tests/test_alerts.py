"""Tests for internal.alerts."""

import asyncio
import os
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from internal.models import Alert, Profile, utc_now
from tests.conftest import Register, RunStatement, pair

Headers = dict[str, str]
NOW = utc_now()


def _add_alert(run_statement: RunStatement, elder_name: str = 'Amma', **values: object) -> str:
    """Store an alert for the named elder and return its id."""
    query = select(Profile.id).where(Profile.role == 'elder', Profile.display_name == elder_name)
    alert_id = uuid4()
    alert = {
        'id': alert_id,
        'elder_id': run_statement(query)[0].id,
        'alert_type': 'no_activity',
        'status': 'open',
        'missed_deadline_at': NOW,
        'created_at': NOW,
    }
    run_statement(insert(Alert).values(**(alert | values)))
    return str(alert_id)


def _listed_ids(client: TestClient, caregiver: Headers, query: str = '') -> list[str]:
    """Return the ids of the listed alerts."""
    response = client.get(f'/alerts{query}', headers=caregiver)
    assert response.status_code == 200
    return [alert['id'] for alert in response.json()['alerts']]


@pytest.fixture(name='elder')
def fixture_elder(register: Register) -> Headers:
    """An elder called Amma."""
    return register('elder', 'Amma')


@pytest.fixture(name='priya')
def fixture_priya(client: TestClient, register: Register, elder: Headers) -> Headers:
    """A caregiver linked to Amma."""
    caregiver = register('caregiver', 'Priya')
    pair(client, elder, caregiver)
    return caregiver


def test_alert_has_the_agreed_fields(
    client: TestClient, priya: Headers, run_statement: RunStatement
) -> None:
    """Happy path: list and detail return the same object, without the missed deadline."""
    alert_id = _add_alert(run_statement)
    elder_id = run_statement(select(Profile.id).where(Profile.role == 'elder'))[0].id
    expected = {
        'id': alert_id,
        'elder': {'id': str(elder_id), 'display_name': 'Amma'},
        'alert_type': 'no_activity',
        'status': 'open',
        'created_at': NOW.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'activity_resumed_at': None,
        'resolved_at': None,
        'resolved_by': None,
    }

    assert client.get('/alerts', headers=priya).json() == {'alerts': [expected]}
    assert client.get(f'/alerts/{alert_id}', headers=priya).json() == expected


def test_alerts_are_filtered_and_sorted(
    client: TestClient, priya: Headers, run_statement: RunStatement
) -> None:
    """Edge case: open alerts by default, newest first."""
    ids = [
        _add_alert(
            run_statement,
            missed_deadline_at=NOW - timedelta(days=age),
            created_at=NOW - timedelta(days=age),
            status=status,
        )
        for age, status in ((2, 'open'), (0, 'open'), (1, 'resolved'))
    ]

    assert _listed_ids(client, priya) == [ids[1], ids[0]]
    assert _listed_ids(client, priya, '?status=open') == [ids[1], ids[0]]
    assert _listed_ids(client, priya, '?status=resolved') == [ids[2]]
    assert _listed_ids(client, priya, '?status=all') == [ids[1], ids[2], ids[0]]


def test_only_the_newest_50_alerts_are_listed(
    client: TestClient, priya: Headers, run_statement: RunStatement
) -> None:
    """Edge case: the oldest of 51 alerts is left out."""
    ids = [
        _add_alert(
            run_statement,
            missed_deadline_at=NOW - timedelta(days=age),
            created_at=NOW - timedelta(days=age),
        )
        for age in range(51)
    ]

    assert _listed_ids(client, priya) == ids[:50]


def test_acknowledge_resolves_for_all_caregivers(
    client: TestClient,
    register: Register,
    elder: Headers,
    priya: Headers,
    run_statement: RunStatement,
) -> None:
    """FR-6.3: the first caregiver resolves it; a second call changes nothing."""
    arun = register('caregiver', 'Arun')
    pair(client, elder, arun)
    alert_id = _add_alert(run_statement)

    response = client.post(f'/alerts/{alert_id}/acknowledge', headers=priya)

    assert response.status_code == 200
    resolved = response.json()
    assert (resolved['status'], resolved['resolved_by']) == ('resolved', 'Priya')
    assert resolved['resolved_at'] is not None
    assert client.post(f'/alerts/{alert_id}/acknowledge', headers=arun).json() == resolved
    assert client.get(f'/alerts/{alert_id}', headers=arun).json() == resolved
    assert not _listed_ids(client, arun)

    client.delete('/devices/me', headers=priya)
    assert client.get(f'/alerts/{alert_id}', headers=arun).json()['resolved_by'] is None


def test_acknowledge_leaves_other_alerts_open(
    client: TestClient, priya: Headers, run_statement: RunStatement
) -> None:
    """Edge case: every alert is resolved on its own."""
    first = _add_alert(run_statement)
    second = _add_alert(run_statement, missed_deadline_at=NOW - timedelta(days=1))

    client.post(f'/alerts/{first}/acknowledge', headers=priya)

    assert _listed_ids(client, priya) == [second]


def test_alerts_of_other_elders_are_hidden(
    client: TestClient, register: Register, priya: Headers, run_statement: RunStatement
) -> None:
    """AC-8: a caregiver who is not linked gets 404 and cannot resolve the alert."""
    register('elder', 'Appa')
    foreign_id = _add_alert(run_statement, 'Appa')

    assert not _listed_ids(client, priya, '?status=all')
    for alert_id in (foreign_id, str(uuid4())):
        assert client.get(f'/alerts/{alert_id}', headers=priya).status_code == 404
        response = client.post(f'/alerts/{alert_id}/acknowledge', headers=priya)
        assert response.status_code == 404
        assert response.json() == {'detail': 'Alert not found'}
    stored = run_statement(select(Alert.status).where(Alert.id == UUID(foreign_id)))
    assert stored[0].status == 'open'


@pytest.mark.parametrize(
    ('method', 'path'),
    [('GET', ''), ('GET', f'/{uuid4()}'), ('POST', f'/{uuid4()}/acknowledge')],
)
def test_only_caregivers_see_alerts(
    client: TestClient, elder: Headers, method: str, path: str
) -> None:
    """Error path: an elder gets 403, an unknown caller 401."""
    assert client.request(method, f'/alerts{path}', headers=elder).status_code == 403
    assert client.request(method, f'/alerts{path}').status_code == 401


def test_invalid_requests_are_refused(client: TestClient, priya: Headers) -> None:
    """Malformed input: an unknown filter and a broken id get 422."""
    assert client.get('/alerts?status=closed', headers=priya).status_code == 422
    assert client.get('/alerts/1', headers=priya).status_code == 422
    assert client.post('/alerts/1/acknowledge', headers=priya).status_code == 422


@pytest.mark.skipif(
    not os.environ.get('TEST_DATABASE_URL', '').startswith('postgresql'),
    reason='SQLite has no row locks',
)
def test_simultaneous_acknowledgements_agree(
    app: FastAPI,
    client: TestClient,
    register: Register,
    elder: Headers,
    priya: Headers,
    run_statement: RunStatement,
) -> None:
    """Edge case: caregivers who tap at the same moment all see the same resolver."""
    arun = register('caregiver', 'Arun')
    pair(client, elder, arun)
    alert_id = _add_alert(run_statement)

    async def _acknowledge_all() -> list[str]:
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url='http://test') as async_client,
        ):
            responses = await asyncio.gather(
                *(
                    async_client.post(f'/alerts/{alert_id}/acknowledge', headers=headers)
                    for headers in (priya, arun) * 5
                )
            )
        return [response.json()['resolved_by'] for response in responses]

    assert len(set(asyncio.run(_acknowledge_all()))) == 1
