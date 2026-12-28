"""Heartbeats: an elder's phone reports activity and by when it expects the next one.

Only the latest deadline is kept (kinsync-docs ADR-0007). A history would show when the elder gets
up every day.
"""

import logging
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, status
from pydantic import AwareDatetime, Field
from sqlalchemy import update

from internal.auth import CurrentElder, invalid_token_error
from internal.database import SessionDependency
from internal.models import Alert, CheckIn, utc_now
from internal.profiles import lock_profile
from internal.schemas import StrictRequest, error_responses

MAX_DEADLINE_DISTANCE = timedelta(hours=72)
MAX_SEQUENCE = 2**63 - 1

logger = logging.getLogger(__name__)

router = APIRouter(tags=['check-ins'])


class HeartbeatRequest(StrictRequest):
    """A sign of activity; it says nothing about what the elder did."""

    sequence: Annotated[int, Field(strict=True, gt=0, le=MAX_SEQUENCE)]
    next_deadline_at: AwareDatetime


@router.post(
    '/heartbeat',
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)
async def receive_heartbeat(
    heartbeat: HeartbeatRequest, elder: CurrentElder, session: SessionDependency
) -> None:
    """Replace the elder's check-in deadline, unless a newer heartbeat has already arrived.

    Raises:
        HTTPException: with status 422 if the deadline is not in the future or too far away.
    """
    now = utc_now()
    if not now < heartbeat.next_deadline_at <= now + MAX_DEADLINE_DISTANCE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='The deadline must be within the next 72 hours',
        )
    # The lock keeps two heartbeats of the same elder from overwriting each other.
    if await lock_profile(session, elder.id) is None:
        raise invalid_token_error()
    check_in = await session.get(CheckIn, elder.id)
    if check_in is None:
        check_in = CheckIn(elder_id=elder.id)
        session.add(check_in)
    elif heartbeat.sequence <= check_in.sequence:
        return
    check_in.sequence = heartbeat.sequence
    check_in.next_deadline_at = heartbeat.next_deadline_at
    check_in.received_at = now
    # The alert stays open until a caregiver resolves it (FR-4.6).
    await session.execute(
        update(Alert)
        .where(
            Alert.elder_id == elder.id,
            Alert.resolved_at.is_(None),
            Alert.activity_resumed_at.is_(None),
        )
        .values(activity_resumed_at=now)
    )
    await session.commit()
    logger.info('Moved the check-in deadline of elder %s', elder.id)
