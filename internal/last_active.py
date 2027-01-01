"""When an elder last used the phone, and the "Check now" request of a caregiver (FR-9).

Rules: kinsync-docs ADR-0008. Only the newest time is kept. Nothing here may change a check-in
deadline or an alert: a phone that reports by itself must not hide an emergency (FR-9.6).
"""

import logging
import math
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AwareDatetime, BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth import CurrentCaregiver, CurrentElder, invalid_token_error
from internal.database import SessionDependency
from internal.models import Device, LastActive, Pairing, utc_now
from internal.profiles import forget_push_token, lock_profile
from internal.push import LastActiveRequester, PushError, UnregisteredTokenError
from internal.rate_limit import RateLimitExceeded
from internal.schemas import StrictRequest, error_responses

# The clock of a phone may be slightly ahead of the server's.
MAX_CLOCK_DIFFERENCE = timedelta(minutes=5)
MAX_AGE = timedelta(days=365)
CHECK_PAUSE = timedelta(minutes=5)

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/last-active', tags=['last active'])


class LastActiveRequest(StrictRequest):
    """When the phone was last used; it says nothing about what the elder did."""

    last_active_at: AwareDatetime


class CheckResponse(BaseModel):
    """When the elder's phone was asked. A report from this time on is the answer."""

    requested_at: datetime


def get_last_active_requester(request: Request) -> LastActiveRequester | None:
    """Return the sender of silent pushes, or None if pushes are not configured."""
    requester: LastActiveRequester | None = request.app.state.push_sender
    return requester


@router.put(
    '',
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)
async def report_last_active(
    report: LastActiveRequest, elder: CurrentElder, session: SessionDependency
) -> None:
    """Store when the elder's phone was last used, unless a later time is already known.

    Raises:
        HTTPException: with status 422 if the time is in the future or implausibly old.
    """
    now = utc_now()
    if not now - MAX_AGE <= report.last_active_at <= now + MAX_CLOCK_DIFFERENCE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='The time must be within the last year and not in the future',
        )
    last_active_at = min(report.last_active_at.replace(microsecond=0), now)
    # The lock keeps two reports of the same elder from overwriting each other.
    if await lock_profile(session, elder.id) is None:
        raise invalid_token_error()
    stored = await session.get(LastActive, elder.id)
    if stored is None:
        session.add(LastActive(elder_id=elder.id, last_active_at=last_active_at, reported_at=now))
    else:
        stored.last_active_at = max(stored.last_active_at, last_active_at)
        stored.reported_at = now
    await session.commit()
    logger.debug('Updated the last active time of elder %s', elder.id)


@router.delete(
    '',
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)
async def stop_sharing(elder: CurrentElder, session: SessionDependency) -> None:
    """Delete the stored time, because the elder has switched sharing off (FR-9.4)."""
    await session.execute(delete(LastActive).where(LastActive.elder_id == elder.id))
    await session.commit()
    logger.info('Deleted the last active time of elder %s', elder.id)


async def _require_link(session: AsyncSession, elder_id: UUID, caregiver_id: UUID) -> None:
    """Lock the elder's profile and check that the caregiver is linked to it.

    Raises:
        HTTPException: with status 404 if the elder is unknown or not linked to the caregiver.
    """
    elder = await lock_profile(session, elder_id)
    pairing_id = await session.scalar(
        select(Pairing.id).where(Pairing.elder_id == elder_id, Pairing.caregiver_id == caregiver_id)
    )
    if elder is None or pairing_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Elder not found')


async def _get_push_token(session: AsyncSession, elder_id: UUID) -> str:
    """Return the push token of an elder who shares the last active time.

    Raises:
        HTTPException: with status 409 if no time is shared or the phone cannot be reached.
    """
    fcm_token: str | None = await session.scalar(
        select(Device.fcm_token)
        .join(LastActive, LastActive.elder_id == Device.profile_id)
        .where(Device.profile_id == elder_id)
    )
    if fcm_token is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail='This phone cannot be asked at the moment'
        )
    return fcm_token


async def _start_check(
    session: AsyncSession, elder_id: UUID, caregiver_id: UUID, now: datetime
) -> None:
    """Note who checks and when. The limit counts the checks of all caregivers of the elder.

    Raises:
        RateLimitExceeded: if the elder's phone was asked less than five minutes ago.
    """
    last_checked_at: datetime | None = await session.scalar(
        select(func.max(Pairing.last_checked_at)).where(Pairing.elder_id == elder_id)
    )
    if last_checked_at is not None and now < last_checked_at + CHECK_PAUSE:
        wait = last_checked_at + CHECK_PAUSE - now
        raise RateLimitExceeded(math.ceil(wait.total_seconds()))
    await session.execute(
        update(Pairing)
        .where(Pairing.elder_id == elder_id, Pairing.caregiver_id == caregiver_id)
        .values(last_checked_at=now)
    )


@router.post(
    '/{elder_id}/check',
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)
async def check_last_active(
    elder_id: UUID,
    caregiver: CurrentCaregiver,
    session: SessionDependency,
    requester: Annotated[LastActiveRequester | None, Depends(get_last_active_requester)],
) -> CheckResponse:
    """Ask the elder's phone to report when it was last used (FR-9.3).

    Raises:
        HTTPException: with status 404 if the elder is not linked to the caller, 409 if no time is
            shared, or 503 if the push could not be sent.
        RateLimitExceeded: if the phone was asked less than five minutes ago.
    """
    now = utc_now()
    await _require_link(session, elder_id, caregiver.id)
    fcm_token = await _get_push_token(session, elder_id)
    await _start_check(session, elder_id, caregiver.id, now)
    # Stored before the push is sent, so no lock is held while waiting for Google.
    caregiver_id = caregiver.id
    await session.commit()
    try:
        if requester is None:
            raise PushError('Pushes are not configured')
        await requester.request_last_active(fcm_token)
    except PushError as exc:
        logger.warning('Asking the phone of elder %s failed: %s', elder_id, exc)
        if isinstance(exc, UnregisteredTokenError):
            await forget_push_token(session, elder_id, fcm_token)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='The phone could not be asked'
        ) from exc
    logger.info('Caregiver %s asked the phone of elder %s', caregiver_id, elder_id)
    return CheckResponse(requested_at=now)
