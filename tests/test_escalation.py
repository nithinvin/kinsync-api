"""Tests for internal.escalation: from a missed deadline to the push."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from internal import escalation
from internal.config import get_settings
from internal.database import create_engine, create_session_factory
from internal.escalation import (
    MAX_PUSH_ATTEMPTS,
    SessionFactory,
    open_missed_alerts,
    send_due_pushes,
)
from internal.models import Alert, AlertDelivery, CheckIn, Device, Profile, utc_now
from internal.push import AlertPush, PushError, UnregisteredTokenError
from tests.conftest import Register, RunStatement, pair

Headers = dict[str, str]


class FakeSender:  # pylint: disable=too-few-public-methods
    """Records pushes and fails for the tokens it is told to."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, AlertPush]] = []
        self.errors: dict[str, PushError] = {}

    @property
    def tokens(self) -> list[str]:
        """Return the tokens in the order in which they were tried."""
        return [token for token, _ in self.sent]

    async def send(self, fcm_token: str, push: AlertPush) -> None:
        """Record the push and raise the prepared error."""
        self.sent.append((fcm_token, push))
        if fcm_token in self.errors:
            raise self.errors[fcm_token]


class Clock:
    """The time as seen by the escalation."""

    def __init__(self) -> None:
        self.now = utc_now()

    def advance(self, **duration: int) -> None:
        """Move the time forward."""
        self.now += timedelta(**duration)


def _run(action: Callable[[SessionFactory], Awaitable[None]]) -> None:
    """Run an escalation step on the test database."""

    async def _run_on_own_engine() -> None:
        engine = create_engine(get_settings())
        try:
            await action(create_session_factory(engine))
        finally:
            await engine.dispose()

    asyncio.run(_run_on_own_engine())


def _check(sender: FakeSender) -> None:
    """Do what the scheduler does every minute."""
    _run(open_missed_alerts)
    _run(lambda session_factory: send_due_pushes(session_factory, sender))


def _send_heartbeat(client: TestClient, elder: Headers, sequence: int, deadline: datetime) -> None:
    """Report activity of the elder."""
    body = {'sequence': sequence, 'next_deadline_at': deadline.isoformat()}
    assert client.post('/heartbeat', headers=elder, json=body).status_code == 204


@pytest.fixture(name='clock')
def fixture_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Control the time of the escalation; the API keeps the real time."""
    clock = Clock()
    monkeypatch.setattr(escalation, 'utc_now', lambda: clock.now)
    return clock


@pytest.fixture(name='elder')
def fixture_elder(client: TestClient, register: Register) -> Headers:
    """Amma with two caregivers; her deadline is in one hour."""
    elder = register('elder', 'Amma')
    for name in ('Priya', 'Arun'):
        caregiver = register('caregiver', name)
        pair(client, elder, caregiver)
        client.put('/devices/me/push-token', headers=caregiver, json={'fcm_token': name})
    _send_heartbeat(client, elder, 1, utc_now() + timedelta(hours=1))
    return elder


@pytest.mark.usefixtures('elder')
def test_missed_deadline_alerts_every_caregiver_once(
    clock: Clock, run_statement: RunStatement
) -> None:
    """AC-3 and AC-8: one alert and one push per caregiver, however often the check runs."""
    sender = FakeSender()
    deadline = run_statement(select(CheckIn.next_deadline_at))[0].next_deadline_at

    clock.now = deadline - timedelta(seconds=1)
    _check(sender)
    assert not run_statement(select(Alert.id))

    clock.now = deadline
    _check(sender)
    for _ in range(3):
        clock.advance(days=1)
        _check(sender)

    alerts = run_statement(
        select(Alert.id, Alert.alert_type, Alert.status, Alert.missed_deadline_at, Alert.created_at)
    )
    assert [tuple(alert)[1:] for alert in alerts] == [('no_activity', 'open', deadline, deadline)]
    assert sorted(sender.tokens) == ['Arun', 'Priya']
    assert sender.sent[0][1] == AlertPush(
        alert_id=alerts[0].id,
        alert_type='no_activity',
        created_at=deadline.strftime('%Y-%m-%dT%H:%M:%SZ'),
        elder_name='Amma',
    )
    deliveries = run_statement(
        select(AlertDelivery.attempts, AlertDelivery.next_attempt_at, AlertDelivery.sent_at)
    )
    assert [tuple(delivery) for delivery in deliveries] == [(1, None, deadline)] * 2


def test_heartbeat_in_time_prevents_the_alert(
    client: TestClient, elder: Headers, clock: Clock, run_statement: RunStatement
) -> None:
    """AC-4: a moved deadline is what counts."""
    _send_heartbeat(client, elder, 2, utc_now() + timedelta(hours=30))

    clock.advance(hours=2)
    _check(FakeSender())

    assert not run_statement(select(Alert.id))


def test_next_missed_deadline_opens_another_alert(
    client: TestClient, elder: Headers, clock: Clock, run_statement: RunStatement
) -> None:
    """Edge case: after new activity the switch is armed again, even with the old alert open."""
    sender = FakeSender()
    clock.advance(hours=2)
    _check(sender)
    _send_heartbeat(client, elder, 2, utc_now() + timedelta(hours=30))

    clock.advance(hours=30)
    _check(sender)

    assert len(run_statement(select(Alert.id))) == 2
    assert len(sender.sent) == 4


@pytest.mark.usefixtures('client')
def test_elder_without_caregivers_gets_an_alert_without_pushes(
    client: TestClient, register: Register, clock: Clock, run_statement: RunStatement
) -> None:
    """Edge case: the alert is there for a caregiver who is linked later."""
    _send_heartbeat(client, register('elder'), 1, utc_now() + timedelta(hours=1))
    sender = FakeSender()

    clock.advance(hours=2)
    _check(sender)

    assert len(run_statement(select(Alert.id))) == 1
    assert not sender.sent


@pytest.mark.usefixtures('elder')
def test_changes_after_the_search_are_respected(
    clock: Clock, run_statement: RunStatement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: a heartbeat or a withdrawal between the search and the lock prevents the alert."""
    lock_profile = escalation.lock_profile
    changes = [
        update(CheckIn).values(next_deadline_at=clock.now + timedelta(hours=40)),
        delete(Profile).where(Profile.role == 'elder'),
    ]

    async def _change_then_lock(session: object, elder_id: UUID) -> Profile | None:
        await session.execute(changes.pop(0))  # type: ignore[attr-defined]
        await session.commit()  # type: ignore[attr-defined]
        return await lock_profile(session, elder_id)  # type: ignore[arg-type]

    monkeypatch.setattr(escalation, 'lock_profile', _change_then_lock)

    clock.advance(hours=2)
    _run(open_missed_alerts)
    clock.advance(hours=40)
    _run(open_missed_alerts)

    assert not changes
    assert not run_statement(select(Alert.id))


@pytest.mark.usefixtures('elder')
def test_failed_push_is_repeated_with_growing_pauses(
    clock: Clock, run_statement: RunStatement
) -> None:
    """Error path: at most ten attempts, while the other caregiver gets exactly one push."""
    sender = FakeSender()
    sender.errors['Priya'] = PushError('no network')
    clock.advance(hours=2)
    start = clock.now
    attempt_minutes = []

    for minute in range(24 * 60):
        clock.now = start + timedelta(minutes=minute)
        tried_before = sender.tokens.count('Priya')
        if minute == 0:
            _check(sender)
        elif _is_due(run_statement, clock.now):
            _check(sender)
        if sender.tokens.count('Priya') > tried_before:
            attempt_minutes.append(minute)
        if not _is_waiting(run_statement):
            break

    assert attempt_minutes == [0, 1, 3, 7, 15, 30, 60, 120, 240, 480]
    assert len(attempt_minutes) == MAX_PUSH_ATTEMPTS
    assert sender.tokens.count('Arun') == 1


def _next_attempts(run_statement: RunStatement) -> list[datetime]:
    """Return the times of all pushes that are still waiting."""
    rows = run_statement(
        select(AlertDelivery.next_attempt_at).where(AlertDelivery.next_attempt_at.is_not(None))
    )
    return [row.next_attempt_at for row in rows]


def _is_waiting(run_statement: RunStatement) -> bool:
    """Tell whether any push will be tried again."""
    return bool(_next_attempts(run_statement))


def _is_due(run_statement: RunStatement, now: datetime) -> bool:
    """Tell whether a push has to be tried now."""
    return any(next_attempt_at <= now for next_attempt_at in _next_attempts(run_statement))


@pytest.mark.usefixtures('elder')
def test_push_succeeds_after_a_failure(clock: Clock, run_statement: RunStatement) -> None:
    """Happy path after an error: the second attempt is stored as sent."""
    sender = FakeSender()
    sender.errors['Priya'] = PushError('no network')
    clock.advance(hours=2)
    _check(sender)
    sender.errors.clear()

    clock.advance(seconds=59)
    _check(sender)
    assert sender.tokens.count('Priya') == 1
    clock.advance(seconds=1)
    _check(sender)

    assert sender.tokens.count('Priya') == 2
    rows = run_statement(select(AlertDelivery.attempts, AlertDelivery.sent_at))
    assert sorted(row.attempts for row in rows) == [1, 2]
    assert all(row.sent_at is not None for row in rows)


@pytest.mark.parametrize('event', ['resolved', 'active again'])
def test_failed_push_is_dropped_when_no_longer_true(
    client: TestClient, register: Register, clock: Clock, event: str
) -> None:
    """Edge case: no late "no sign of activity" after the elder is back or somebody took care."""
    elder, caregiver = register('elder'), register('caregiver')
    pair(client, elder, caregiver)
    client.put('/devices/me/push-token', headers=caregiver, json={'fcm_token': 'Priya'})
    _send_heartbeat(client, elder, 1, utc_now() + timedelta(hours=1))
    sender = FakeSender()
    sender.errors['Priya'] = PushError('no network')
    clock.advance(hours=2)
    _check(sender)

    if event == 'resolved':
        alert_id = client.get('/alerts', headers=caregiver).json()['alerts'][0]['id']
        client.post(f'/alerts/{alert_id}/acknowledge', headers=caregiver)
    else:
        _send_heartbeat(client, elder, 2, utc_now() + timedelta(hours=70))
    clock.advance(hours=1)
    _check(sender)

    assert sender.tokens == ['Priya']


def test_unregistered_token_is_deleted_until_a_new_one_arrives(
    client: TestClient, register: Register, clock: Clock, run_statement: RunStatement
) -> None:
    """Error path: a dead token is not tried again; a new one gets the push."""
    elder, caregiver = register('elder'), register('caregiver')
    pair(client, elder, caregiver)
    client.put('/devices/me/push-token', headers=caregiver, json={'fcm_token': 'old'})
    _send_heartbeat(client, elder, 1, utc_now() + timedelta(hours=1))
    sender = FakeSender()
    sender.errors['old'] = UnregisteredTokenError('gone')
    clock.advance(hours=2)
    _check(sender)

    assert {row.fcm_token for row in run_statement(select(Device.fcm_token))} == {None}
    clock.advance(hours=1)
    _check(sender)
    assert sender.tokens == ['old']

    client.put('/devices/me/push-token', headers=caregiver, json={'fcm_token': 'new'})
    _check(sender)
    assert sender.tokens == ['old', 'new']


def test_new_token_survives_the_failure_of_the_old_one(
    client: TestClient, register: Register, clock: Clock, run_statement: RunStatement
) -> None:
    """Edge case: the app sends a new token while the push to the old one is on its way."""
    elder, caregiver = register('elder'), register('caregiver')
    pair(client, elder, caregiver)
    client.put('/devices/me/push-token', headers=caregiver, json={'fcm_token': 'old'})
    _send_heartbeat(client, elder, 1, utc_now() + timedelta(hours=1))

    class ReplacingSender(FakeSender):  # pylint: disable=too-few-public-methods
        """Stores a new token before it reports the old one as unregistered."""

        async def send(self, fcm_token: str, push: AlertPush) -> None:
            await asyncio.to_thread(
                run_statement,
                update(Device).where(Device.fcm_token == 'old').values(fcm_token='new'),
            )
            raise UnregisteredTokenError('gone')

    clock.advance(hours=2)
    _check(ReplacingSender())

    tokens = {row.fcm_token for row in run_statement(select(Device.fcm_token))}
    assert tokens == {None, 'new'}
