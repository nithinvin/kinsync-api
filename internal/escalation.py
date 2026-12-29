"""The dead-man's switch: missed check-in deadlines become alerts, and alerts become pushes."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from internal.models import (
    Alert,
    AlertDelivery,
    AlertStatus,
    AlertType,
    CheckIn,
    Device,
    Pairing,
    Profile,
    utc_now,
)
from internal.profiles import lock_profile
from internal.push import AlertPush, PushError, PushSender, UnregisteredTokenError

# The pause after each failed attempt; the last attempt has none (kinsync-docs api-contract.md, §5).
RETRY_PAUSES = tuple(timedelta(minutes=minutes) for minutes in (1, 2, 4, 8, 15, 30, 60, 120, 240))
MAX_PUSH_ATTEMPTS = len(RETRY_PAUSES) + 1

SessionFactory = async_sessionmaker[AsyncSession]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _DuePush:
    """One push that has to be sent now."""

    caregiver_id: UUID
    fcm_token: str
    attempts: int
    push: AlertPush


def _missed_without_alert(now: datetime) -> ColumnElement[bool]:
    """Match check-ins whose deadline has passed and has no alert yet."""
    alert_exists = exists().where(
        Alert.elder_id == CheckIn.elder_id, Alert.missed_deadline_at == CheckIn.next_deadline_at
    )
    return and_(CheckIn.next_deadline_at <= now, ~alert_exists)


async def _open_alert(session: AsyncSession, elder_id: UUID, now: datetime) -> None:
    """Create the alert of one elder together with a push for each linked caregiver."""
    # A heartbeat may have moved the deadline in the meantime. It takes the same lock.
    if await lock_profile(session, elder_id) is None:
        return
    deadline = await session.scalar(
        select(CheckIn.next_deadline_at).where(
            CheckIn.elder_id == elder_id, _missed_without_alert(now)
        )
    )
    if deadline is None:
        return
    alert = Alert(
        elder_id=elder_id,
        alert_type=AlertType.NO_ACTIVITY,
        status=AlertStatus.OPEN,
        missed_deadline_at=deadline,
        created_at=now,
    )
    session.add(alert)
    await session.flush()
    caregiver_ids = (
        await session.scalars(select(Pairing.caregiver_id).where(Pairing.elder_id == elder_id))
    ).all()
    session.add_all(
        AlertDelivery(alert_id=alert.id, caregiver_id=caregiver_id, next_attempt_at=now)
        for caregiver_id in caregiver_ids
    )
    await session.commit()
    logger.info('Opened alert %s for %d caregivers', alert.id, len(caregiver_ids))


async def open_missed_alerts(session_factory: SessionFactory) -> None:
    """Create one alert for every check-in deadline that has passed (FR-4.4)."""
    now = utc_now()
    async with session_factory() as session:
        elder_ids = (
            await session.scalars(select(CheckIn.elder_id).where(_missed_without_alert(now)))
        ).all()
    for elder_id in elder_ids:
        async with session_factory() as session:
            await _open_alert(session, elder_id, now)


async def _find_due_pushes(session: AsyncSession, now: datetime) -> Sequence[_DuePush]:
    """Return the pushes to send now, oldest alert first.

    An alert that is resolved, or whose elder is active again, is no longer pushed: the message
    would be wrong by then.
    """
    rows = await session.execute(
        select(AlertDelivery, Alert, Profile.display_name, Device.fcm_token)
        .join(Alert, Alert.id == AlertDelivery.alert_id)
        .join(Profile, Profile.id == Alert.elder_id)
        .join(Device, Device.profile_id == AlertDelivery.caregiver_id)
        .where(
            AlertDelivery.next_attempt_at <= now,
            Alert.status == AlertStatus.OPEN,
            Alert.activity_resumed_at.is_(None),
            Device.fcm_token.is_not(None),
        )
        .order_by(Alert.created_at, Alert.id)
    )
    return [
        _DuePush(
            caregiver_id=delivery.caregiver_id,
            fcm_token=fcm_token,
            attempts=delivery.attempts,
            push=AlertPush(
                alert_id=alert.id,
                alert_type=alert.alert_type,
                created_at=alert.created_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
                elder_name=elder_name,
            ),
        )
        for delivery, alert, elder_name, fcm_token in rows
    ]


async def _update_delivery(session: AsyncSession, due_push: _DuePush, **values: object) -> None:
    """Change the stored state of one push and commit."""
    await session.execute(
        update(AlertDelivery)
        .where(
            AlertDelivery.alert_id == due_push.push.alert_id,
            AlertDelivery.caregiver_id == due_push.caregiver_id,
        )
        .values(**values)
    )
    await session.commit()


async def _send_push(session: AsyncSession, sender: PushSender, due_push: _DuePush) -> None:
    """Try one push. The attempt is stored first, so a crash cannot cause endless attempts."""
    attempts = due_push.attempts + 1
    next_attempt_at = None
    if attempts < MAX_PUSH_ATTEMPTS:
        next_attempt_at = utc_now() + RETRY_PAUSES[attempts - 1]
    await _update_delivery(session, due_push, attempts=attempts, next_attempt_at=next_attempt_at)
    alert_id, caregiver_id = due_push.push.alert_id, due_push.caregiver_id
    try:
        await sender.send(due_push.fcm_token, due_push.push)
    except PushError as exc:
        logger.warning(
            'Push of alert %s to caregiver %s failed (attempt %d of %d): %s',
            alert_id,
            caregiver_id,
            attempts,
            MAX_PUSH_ATTEMPTS,
            exc,
        )
        if isinstance(exc, UnregisteredTokenError):
            await _forget_token(session, due_push)
        return
    await _update_delivery(session, due_push, sent_at=utc_now(), next_attempt_at=None)
    logger.info('Pushed alert %s to caregiver %s', alert_id, caregiver_id)


async def _forget_token(session: AsyncSession, due_push: _DuePush) -> None:
    """Delete an unregistered token, unless the app has sent a new one in the meantime."""
    await session.execute(
        update(Device)
        .where(Device.profile_id == due_push.caregiver_id, Device.fcm_token == due_push.fcm_token)
        .values(fcm_token=None)
    )
    await session.commit()


async def send_due_pushes(session_factory: SessionFactory, sender: PushSender) -> None:
    """Send new pushes and try failed ones again (FR-4.5)."""
    async with session_factory() as session:
        due_pushes = await _find_due_pushes(session, utc_now())
    for due_push in due_pushes:
        async with session_factory() as session:
            await _send_push(session, sender, due_push)
