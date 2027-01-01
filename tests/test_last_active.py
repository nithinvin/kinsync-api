"""Tests for internal.last_active."""

import asyncio
import os
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from internal import last_active
from internal.models import Alert, CheckIn, Device, LastActive, Pairing, Profile, utc_now
from internal.push import PushError, UnregisteredTokenError
from tests.conftest import Register, RunStatement, pair

Headers = dict[str, str]

UNKNOWN_ID = '6f3c0f0e-0000-4000-8000-000000000001'
ELDER_TOKEN = 'elder:token'

needs_postgresql = pytest.mark.skipif(
    not os.environ.get('TEST_DATABASE_URL', '').startswith('postgresql'),
    reason='SQLite has no row locks',
)


class FakeRequester:  # pylint: disable=too-few-public-methods
    """Records the phones that were asked, or fails with the prepared error."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.error: PushError | None = None

    async def request_last_active(self, fcm_token: str) -> None:
        """Record the push."""
        self.tokens.append(fcm_token)
        if self.error is not None:
            raise self.error


@pytest.fixture(name='requester')
def fixture_requester(app: FastAPI, client: TestClient) -> FakeRequester:
    """Replace the connection to Google in the running app."""
    assert client
    requester = FakeRequester()
    app.state.push_sender = requester
    return requester


def _report(client: TestClient, elder: Headers, at: datetime) -> httpx.Response:
    """Report a last active time."""
    response: httpx.Response = client.put(
        '/last-active', headers=elder, json={'last_active_at': at.isoformat()}
    )
    return response


def _check(client: TestClient, caregiver: Headers, elder_id: object) -> httpx.Response:
    """Ask for the current last active time."""
    response: httpx.Response = client.post(f'/last-active/{elder_id}/check', headers=caregiver)
    return response


def _stored(run_statement: RunStatement) -> list[tuple[datetime, datetime]]:
    """Return every stored time with the time of its report."""
    rows = run_statement(select(LastActive.last_active_at, LastActive.reported_at))
    return [(row.last_active_at, row.reported_at) for row in rows]


def _pairing(client: TestClient, headers: Headers) -> dict[str, object]:
    """Return the only pairing of the caller."""
    pairings: list[dict[str, object]] = client.get('/pairings', headers=headers).json()['pairings']
    assert len(pairings) == 1
    return pairings[0]


def _elder_id(run_statement: RunStatement) -> object:
    """Return the id of the only elder."""
    return run_statement(select(Profile.id).where(Profile.role == 'elder'))[0].id


def _share(client: TestClient, register: Register) -> tuple[Headers, Headers]:
    """Link an elder who shares the last active time to a caregiver."""
    elder, caregiver = register('elder'), register('caregiver', 'Priya')
    pair(client, elder, caregiver)
    client.put('/devices/me/push-token', headers=elder, json={'fcm_token': ELDER_TOKEN})
    assert _report(client, elder, utc_now() - timedelta(hours=2)).status_code == 204
    return elder, caregiver


def _iso(value: datetime) -> str:
    """Write a time as the API does."""
    return value.strftime('%Y-%m-%dT%H:%M:%SZ')


def test_report_is_shown_to_the_caregiver_only(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Happy path (FR-9.2): the caregiver sees both times, the elder's list stays without them."""
    elder, caregiver = register('elder'), register('caregiver')
    pair(client, elder, caregiver)
    assert _pairing(client, caregiver)['last_active'] is None
    last_used = utc_now() - timedelta(hours=1)

    response = _report(client, elder, last_used)

    assert response.status_code == 204
    assert response.content == b''
    reported_at = _stored(run_statement)[0][1]
    assert _pairing(client, caregiver)['last_active'] == {
        'at': _iso(last_used),
        'reported_at': _iso(reported_at),
    }
    assert _pairing(client, elder)['last_active'] is None


def test_only_the_newest_time_is_kept(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-9.7: a late, older time does not replace a newer one, but counts as a report."""
    elder = register('elder')
    start = utc_now()
    newest = start - timedelta(minutes=10)
    _report(client, elder, start - timedelta(hours=3))
    _report(client, elder, newest)

    later = start + timedelta(hours=1)
    monkeypatch.setattr(last_active, 'utc_now', lambda: later)
    assert _report(client, elder, start - timedelta(hours=2)).status_code == 204

    assert _stored(run_statement) == [(newest, later)]


def test_report_never_touches_the_alerts(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """FR-9.6: the deadline stays and an open alert is not marked as active again."""
    elder = register('elder')
    deadline = utc_now() + timedelta(hours=1)
    client.post(
        '/heartbeat',
        headers=elder,
        json={'sequence': 1, 'next_deadline_at': deadline.isoformat()},
    )
    run_statement(
        insert(Alert).values(
            elder_id=_elder_id(run_statement),
            alert_type='no_activity',
            status='open',
            missed_deadline_at=utc_now(),
        )
    )

    assert _report(client, elder, utc_now()).status_code == 204

    check_in = run_statement(select(CheckIn.sequence, CheckIn.next_deadline_at))[0]
    assert (check_in.sequence, check_in.next_deadline_at) == (1, deadline)
    alert = run_statement(select(Alert.status, Alert.activity_resumed_at))[0]
    assert (alert.status, alert.activity_resumed_at) == ('open', None)


def test_time_limits(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge case: a clock five minutes ahead is accepted and stored as the present time."""
    now = utc_now()
    monkeypatch.setattr(last_active, 'utc_now', lambda: now)
    elder = register('elder')

    assert _report(client, elder, now - timedelta(days=365, seconds=1)).status_code == 422
    assert _report(client, elder, now + timedelta(minutes=5, seconds=1)).status_code == 422
    assert not _stored(run_statement)
    assert _report(client, elder, now - timedelta(days=365)).status_code == 204
    assert _report(client, elder, now + timedelta(minutes=5)).status_code == 204
    assert _stored(run_statement) == [(now, now)]


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'last_active_at': None},
        {'last_active_at': 'yesterday'},
        {'last_active_at': '2027-01-20T03:15:00'},
        {'last_active_at': '0001-01-01T00:00:00+14:00'},
        {'last_active_at': '9999-12-31T23:59:59-14:00'},
        {'last_active_at': _iso(utc_now()), 'app': 'com.example'},
    ],
)
def test_report_rejects_invalid_input(
    client: TestClient, register: Register, run_statement: RunStatement, body: dict[str, object]
) -> None:
    """Malformed input: bad times and unknown fields such as raw data get 422."""
    response = client.put('/last-active', headers=register('elder'), json=body)

    assert response.status_code == 422
    assert not _stored(run_statement)


def test_roles(client: TestClient, register: Register) -> None:
    """Error path: only an elder reports, only a caregiver checks, and both need a token."""
    elder, caregiver = register('elder'), register('caregiver')
    unknown = {'Authorization': 'Bearer unknown'}

    assert _report(client, caregiver, utc_now()).status_code == 403
    assert client.delete('/last-active', headers=caregiver).status_code == 403
    assert _check(client, elder, UNKNOWN_ID).status_code == 403
    assert _report(client, unknown, utc_now()).status_code == 401
    assert client.delete('/last-active', headers=unknown).status_code == 401
    assert _check(client, unknown, UNKNOWN_ID).status_code == 401


def test_report_of_a_profile_deleted_meanwhile(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Error path: the profile is deleted between the token check and the lock."""

    async def _no_profile(*_args: object) -> None:
        return None

    monkeypatch.setattr(last_active, 'lock_profile', _no_profile)

    assert _report(client, register('elder'), utc_now()).status_code == 401


def test_switching_off_deletes_only_the_own_time(
    client: TestClient, register: Register, run_statement: RunStatement, requester: FakeRequester
) -> None:
    """FR-9.4: the time is gone, a repeated call is harmless, and sharing can start again."""
    elder, caregiver = _share(client, register)
    elder_id = _elder_id(run_statement)
    other = register('elder', 'Appa')
    other_time = utc_now() - timedelta(hours=5)
    _report(client, other, other_time)

    for _ in range(2):
        assert client.delete('/last-active', headers=elder).status_code == 204

    assert [at for at, _ in _stored(run_statement)] == [other_time]
    assert _pairing(client, caregiver)['last_active'] is None
    assert _check(client, caregiver, elder_id).status_code == 409
    assert not requester.tokens
    assert _report(client, elder, utc_now()).status_code == 204
    assert _pairing(client, caregiver)['last_active'] is not None


def test_check_asks_the_phone_and_is_shown_to_the_elder(
    client: TestClient, register: Register, run_statement: RunStatement, requester: FakeRequester
) -> None:
    """Happy path (FR-9.3, FR-9.5): one silent push, and both sides see when it was asked."""
    elder, caregiver = _share(client, register)
    assert _pairing(client, elder)['last_checked_at'] is None

    response = _check(client, caregiver, _elder_id(run_statement))

    assert response.status_code == 202
    requested_at = response.json()['requested_at']
    assert requester.tokens == [ELDER_TOKEN]
    assert _pairing(client, elder)['last_checked_at'] == requested_at
    assert _pairing(client, caregiver)['last_checked_at'] == requested_at

    _report(client, elder, utc_now())
    shown = _pairing(client, caregiver)['last_active']
    assert isinstance(shown, dict)
    assert shown['reported_at'] >= requested_at


def test_checks_of_all_caregivers_share_one_limit(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    requester: FakeRequester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-9.3: the second caregiver waits for the rest of the five minutes."""
    elder, first = _share(client, register)
    second = register('caregiver', 'Arun')
    pair(client, elder, second)
    elder_id = _elder_id(run_statement)
    start = utc_now()

    monkeypatch.setattr(last_active, 'utc_now', lambda: start)
    assert _check(client, first, elder_id).status_code == 202

    monkeypatch.setattr(last_active, 'utc_now', lambda: start + timedelta(minutes=4, seconds=59))
    refused = _check(client, second, elder_id)
    assert refused.status_code == 429
    assert refused.headers['Retry-After'] == '1'
    assert _pairing(client, second)['last_checked_at'] is None
    assert len(requester.tokens) == 1

    monkeypatch.setattr(last_active, 'utc_now', lambda: start + timedelta(minutes=5))
    assert _check(client, second, elder_id).status_code == 202
    assert len(requester.tokens) == 2


def test_check_of_an_elder_who_is_not_linked(
    client: TestClient, register: Register, run_statement: RunStatement, requester: FakeRequester
) -> None:
    """Error path: a stranger gets the same answer for a real and an unknown elder."""
    _share(client, register)
    stranger = register('caregiver', 'Stranger')

    real = _check(client, stranger, _elder_id(run_statement))
    unknown = _check(client, stranger, UNKNOWN_ID)

    assert real.status_code == unknown.status_code == 404
    assert real.json() == unknown.json()
    assert _check(client, stranger, 'not-an-id').status_code == 422
    assert not requester.tokens


def test_check_needs_a_push_token(
    client: TestClient, register: Register, run_statement: RunStatement, requester: FakeRequester
) -> None:
    """Error path: a phone without push address gets 409, and the attempt is not counted."""
    elder, caregiver = _share(client, register)
    run_statement(update(Device).values(fcm_token=None))

    assert _check(client, caregiver, _elder_id(run_statement)).status_code == 409
    assert _pairing(client, elder)['last_checked_at'] is None
    assert not requester.tokens


@pytest.mark.parametrize(
    ('error', 'token_afterwards'),
    [(PushError('down'), ELDER_TOKEN), (UnregisteredTokenError('gone'), None)],
)
def test_failed_push(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    requester: FakeRequester,
    error: PushError,
    token_afterwards: str | None,
) -> None:
    """Error path: 503, the attempt counts, and only an unregistered token is deleted."""
    elder, caregiver = _share(client, register)
    elder_id = _elder_id(run_statement)
    requester.error = error

    assert _check(client, caregiver, elder_id).status_code == 503

    tokens = run_statement(select(Device.fcm_token).where(Device.profile_id == elder_id))
    assert tokens[0].fcm_token == token_afterwards
    assert _pairing(client, elder)['last_checked_at'] is not None


def test_check_without_configured_pushes(
    client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Error path: a server without a push key answers 503."""
    _, caregiver = _share(client, register)

    assert _check(client, caregiver, _elder_id(run_statement)).status_code == 503


@needs_postgresql
def test_simultaneous_checks_send_one_push(
    app: FastAPI, client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Edge case: ten checks at once ask the phone only once."""
    _, caregiver = _share(client, register)
    elder_id = _elder_id(run_statement)
    requester = FakeRequester()

    async def _check_all() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url='http://test') as async_client,
        ):
            app.state.push_sender = requester
            responses = await asyncio.gather(
                *(
                    async_client.post(f'/last-active/{elder_id}/check', headers=caregiver)
                    for _ in range(10)
                )
            )
        return [response.status_code for response in responses]

    assert sorted(asyncio.run(_check_all())) == [202] + [429] * 9
    assert len(requester.tokens) == 1
    assert len(run_statement(select(Pairing.last_checked_at))) == 1
