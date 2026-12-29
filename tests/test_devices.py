"""Tests for internal.devices and the token check in internal.auth."""

import hashlib
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select

from internal.models import (
    Alert,
    AlertDelivery,
    CheckIn,
    Device,
    Pairing,
    PairingCode,
    Profile,
    utc_now,
)
from tests.conftest import Register, RunStatement, pair


def test_register_creates_profile_and_returns_token(
    client: TestClient, run_statement: RunStatement
) -> None:
    """Happy path: the profile is stored with a trimmed name and only the hash of the token."""
    response = client.post(
        '/devices/register',
        json={'role': 'elder', 'display_name': '  Amma ', 'fcm_token': 'abc:123'},
    )

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {'profile_id', 'role', 'token'}
    assert body['role'] == 'elder'
    profiles = run_statement(select(Profile.id, Profile.role, Profile.display_name))
    assert [(str(row.id), row.role, row.display_name) for row in profiles] == [
        (body['profile_id'], 'elder', 'Amma')
    ]
    device = run_statement(select(Device.token_hash, Device.fcm_token))[0]
    assert device.token_hash == hashlib.sha256(body['token'].encode()).hexdigest()
    assert device.fcm_token == 'abc:123'


def test_register_twice_creates_separate_profiles(client: TestClient) -> None:
    """Edge case: registering again gives a new profile and a new token."""
    request = {'role': 'caregiver', 'display_name': 'Priya'}

    first = client.post('/devices/register', json=request).json()
    second = client.post('/devices/register', json=request).json()

    assert first['profile_id'] != second['profile_id']
    assert first['token'] != second['token']


@pytest.mark.parametrize('display_name', ['A', 'x' * 50, 'அம்மா', 'क्\u200dष 👩‍👧'])
def test_register_accepts_valid_names(client: TestClient, display_name: str) -> None:
    """Edge case: length limits, Indian scripts and joined emoji are accepted."""
    response = client.post(
        '/devices/register', json={'role': 'elder', 'display_name': display_name}
    )

    assert response.status_code == 201


@pytest.mark.parametrize(
    'changes',
    [
        {'role': 'doctor'},
        {'role': None},
        {'display_name': ''},
        {'display_name': '   '},
        {'display_name': 'x' * 51},
        {'display_name': 'Am\x00ma'},
        {'display_name': 'Am\nma'},
        {'display_name': 5},
        {'fcm_token': ''},
        {'fcm_token': 'has space'},
        {'fcm_token': 'x' * 4097},
        {'unlock_times': ['07:15']},
    ],
)
def test_register_rejects_invalid_input(client: TestClient, changes: dict[str, object]) -> None:
    """Malformed input: bad values and unknown fields such as raw data get 422."""
    request = {'role': 'elder', 'display_name': 'Amma'} | changes

    assert client.post('/devices/register', json=request).status_code == 422


@pytest.mark.parametrize('content', [b'', b'{', b'[]'])
def test_register_rejects_malformed_body(client: TestClient, content: bytes) -> None:
    """Malformed input: a missing or broken body gets 422."""
    assert client.post('/devices/register', content=content).status_code == 422


def test_register_is_limited_per_address(client: TestClient) -> None:
    """Error path: the eleventh registration within an hour is refused."""
    request = {'role': 'elder', 'display_name': 'Amma'}
    for _ in range(10):
        assert client.post('/devices/register', json=request).status_code == 201

    response = client.post('/devices/register', json=request)

    assert response.status_code == 429
    assert 3500 < int(response.headers['Retry-After']) <= 3600


@pytest.mark.parametrize(
    'headers',
    [
        {},
        {'Authorization': 'Bearer unknown'},
        {'Authorization': 'Bearer '},
        {'Authorization': 'Basic abc'},
    ],
)
def test_invalid_token_is_refused(client: TestClient, headers: dict[str, str]) -> None:
    """Error path: a missing, unknown or malformed token gets 401."""
    response = client.get('/pairings', headers=headers)

    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Bearer'


def test_token_of_deleted_profile_is_refused(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Error path: a token stops working when its profile is deleted."""
    headers = register('elder')
    assert client.get('/pairings', headers=headers).status_code == 200

    run_statement(delete(Profile))

    assert client.get('/pairings', headers=headers).status_code == 401


def test_elder_withdraws_everything(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """FR-7.3: profile, pairings, code, deadline and alerts are gone; the caregiver stays."""
    elder, caregiver = register('elder', 'Amma'), register('caregiver', 'Priya')
    pair(client, elder, caregiver)
    client.post('/pair', headers=elder)
    deadline = (utc_now() + timedelta(hours=20)).isoformat()
    client.post('/heartbeat', headers=elder, json={'sequence': 1, 'next_deadline_at': deadline})
    profile_ids = {row.role: row.id for row in run_statement(select(Profile.role, Profile.id))}
    run_statement(
        insert(Alert).values(
            elder_id=profile_ids['elder'],
            alert_type='no_activity',
            status='open',
            missed_deadline_at=utc_now(),
        )
    )
    alert_id = run_statement(select(Alert.id))[0].id
    run_statement(
        insert(AlertDelivery).values(
            alert_id=alert_id, caregiver_id=profile_ids['caregiver'], attempts=0
        )
    )

    response = client.delete('/devices/me', headers=elder)

    assert response.status_code == 204
    assert response.content == b''
    for table in (Pairing, PairingCode, CheckIn, Alert, AlertDelivery):
        assert not run_statement(select(table)), table.__tablename__
    assert [row.role for row in run_statement(select(Profile.role))] == ['caregiver']
    assert client.get('/pairings', headers=caregiver).json() == {'pairings': []}


def test_caregiver_withdraws_only_themselves(client: TestClient, register: Register) -> None:
    """Happy path: the elder and the other caregiver stay linked."""
    elder, priya, arun = (
        register('elder', 'Amma'),
        register('caregiver', 'Priya'),
        register('caregiver', 'Arun'),
    )
    pair(client, elder, priya)
    pair(client, elder, arun)

    assert client.delete('/devices/me', headers=priya).status_code == 204

    pairings = client.get('/pairings', headers=elder).json()['pairings']
    assert [pairing['profile']['display_name'] for pairing in pairings] == ['Arun']


def test_repeated_withdrawal_gets_401(client: TestClient, register: Register) -> None:
    """Edge case: the token stops working at once, so a repeated call gets 401."""
    elder = register('elder')

    assert client.delete('/devices/me', headers=elder).status_code == 204
    assert client.delete('/devices/me', headers=elder).status_code == 401
    assert client.post('/pair', headers=elder).status_code == 401


@pytest.mark.parametrize('role', ['elder', 'caregiver'])
def test_push_token_is_replaced(
    client: TestClient, register: Register, run_statement: RunStatement, role: str
) -> None:
    """FR-5.1: the newest token of the caller is stored; other phones keep theirs."""
    register('caregiver', 'Arun')
    headers = register(role)

    for token in ('first:token', 'second:token'):
        response = client.put('/devices/me/push-token', headers=headers, json={'fcm_token': token})
        assert response.status_code == 204
        assert response.content == b''

    tokens = [row.fcm_token for row in run_statement(select(Device.fcm_token))]
    assert sorted(tokens, key=str) == [None, 'second:token']


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'fcm_token': None},
        {'fcm_token': ''},
        {'fcm_token': 'has space'},
        {'fcm_token': 'x' * 4097},
        {'fcm_token': 'a:b', 'phone_number': '123'},
    ],
)
def test_push_token_rejects_invalid_input(
    client: TestClient, register: Register, body: dict[str, object]
) -> None:
    """Malformed input: missing or bad tokens and unknown fields get 422."""
    response = client.put('/devices/me/push-token', headers=register('caregiver'), json=body)

    assert response.status_code == 422


def test_push_token_needs_a_device_token(client: TestClient) -> None:
    """Error path: an unknown caller gets 401."""
    assert client.put('/devices/me/push-token', json={'fcm_token': 'a:b'}).status_code == 401
