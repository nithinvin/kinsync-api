"""Tests for internal.devices and the token check in internal.auth."""

import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from internal.models import Device, Profile
from tests.conftest import Register, RunStatement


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
