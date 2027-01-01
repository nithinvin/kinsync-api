"""Pairing: an elder shows a short code and a caregiver redeems it.

Every change to an elder's pairings first locks the elder's profile row. That keeps the limit of
three caregivers correct when several requests arrive at the same time.
"""

import logging
import secrets
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, StringConstraints
from sqlalchemy import and_, delete, insert, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth import CurrentCaregiver, CurrentElder, CurrentProfile
from internal.database import SessionDependency
from internal.models import (
    PAIRING_CODE_LENGTH,
    LastActive,
    Pairing,
    PairingCode,
    Profile,
    Role,
    utc_now,
)
from internal.profiles import lock_profile
from internal.rate_limit import ClientAddress, RateLimitsDependency
from internal.schemas import LinkedProfile, StrictRequest, error_responses

MAX_CAREGIVERS_PER_ELDER = 3
PAIRING_CODE_LIFETIME = timedelta(minutes=10)
PAIRING_CODE_ATTEMPTS = 5

logger = logging.getLogger(__name__)

router = APIRouter(tags=['pairing'])


class PairingCodeResponse(BaseModel):
    """The code the elder reads out to the caregiver."""

    code: str
    expires_at: datetime


class RedeemRequest(StrictRequest):
    """The code as entered by the caregiver."""

    code: Annotated[str, StringConstraints(pattern=rf'^[0-9]{{{PAIRING_CODE_LENGTH}}}$')]


class RedeemResponse(BaseModel):
    """The pairing and the elder it belongs to."""

    pairing_id: UUID
    elder: LinkedProfile


class LastActiveItem(BaseModel):
    """When the elder last used the phone, and when the phone last said so."""

    at: datetime
    reported_at: datetime


class PairingItem(BaseModel):
    """One pairing as seen by the caller."""

    id: UUID
    profile: LinkedProfile
    paired_at: datetime
    last_active: LastActiveItem | None
    last_checked_at: datetime | None


class PairingsResponse(BaseModel):
    """All pairings of the caller, oldest first."""

    pairings: list[PairingItem]


def _generate_code() -> str:
    """Return a random code with leading zeros."""
    return f'{secrets.randbelow(10**PAIRING_CODE_LENGTH):0{PAIRING_CODE_LENGTH}d}'


async def _require_free_place(session: AsyncSession, elder_id: UUID) -> None:
    """Check that the elder can have another caregiver.

    Raises:
        HTTPException: with status 409 if the limit is reached.
    """
    pairing_ids = await session.scalars(select(Pairing.id).where(Pairing.elder_id == elder_id))
    if len(pairing_ids.all()) >= MAX_CAREGIVERS_PER_ELDER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'Already linked to {MAX_CAREGIVERS_PER_ELDER} caregivers',
        )


async def _replace_code(session: AsyncSession, elder_id: UUID) -> PairingCodeResponse:
    """Store a new code for the elder, trying again if another elder already shows it.

    Raises:
        HTTPException: with status 503 if no free code was found.
    """
    for _ in range(PAIRING_CODE_ATTEMPTS):
        now = utc_now()
        code = _generate_code()
        expires_at = now + PAIRING_CODE_LIFETIME
        try:
            async with session.begin_nested():
                await session.execute(
                    delete(PairingCode).where(
                        or_(
                            PairingCode.elder_id == elder_id,
                            and_(PairingCode.code == code, PairingCode.expires_at <= now),
                        )
                    )
                )
                await session.execute(
                    insert(PairingCode).values(elder_id=elder_id, code=code, expires_at=expires_at)
                )
        except IntegrityError:
            logger.info('Pairing code collision, generating another one')
            continue
        return PairingCodeResponse(code=code, expires_at=expires_at)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='No pairing code available'
    )


@router.post(
    '/pair',
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_409_CONFLICT,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)
async def create_pairing_code(
    elder: CurrentElder, session: SessionDependency
) -> PairingCodeResponse:
    """Create a pairing code for the elder; an earlier code stops working.

    Raises:
        HTTPException: with status 409 if three caregivers are already linked.
    """
    await lock_profile(session, elder.id)
    await _require_free_place(session, elder.id)
    pairing_code = await _replace_code(session, elder.id)
    await session.commit()
    logger.info('Created a pairing code for elder %s', elder.id)
    return pairing_code


async def _use_code(session: AsyncSession, code: str) -> Profile:
    """Delete a valid code and return its elder, whose profile row is then locked.

    Raises:
        HTTPException: with status 404 if the code is wrong, used or expired.
    """
    valid_code = and_(PairingCode.code == code, PairingCode.expires_at > utc_now())
    elder_id = await session.scalar(select(PairingCode.elder_id).where(valid_code))
    elder = await lock_profile(session, elder_id) if elder_id else None
    if elder is not None:
        # The code may have been used or replaced while this request waited for the lock.
        used_code = await session.scalar(
            delete(PairingCode)
            .where(valid_code, PairingCode.elder_id == elder.id)
            .returning(PairingCode.code)
        )
        if used_code is not None:
            return elder
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Pairing code is not valid')


async def _link(session: AsyncSession, elder_id: UUID, caregiver_id: UUID) -> UUID:
    """Return the id of the pairing between the two profiles, creating it if needed.

    Raises:
        HTTPException: with status 409 if the elder already has three caregivers.
    """
    existing_id = await session.scalar(
        select(Pairing.id).where(Pairing.elder_id == elder_id, Pairing.caregiver_id == caregiver_id)
    )
    if existing_id is not None:
        return existing_id
    await _require_free_place(session, elder_id)
    pairing = Pairing(elder_id=elder_id, caregiver_id=caregiver_id)
    session.add(pairing)
    await session.flush()
    return pairing.id


@router.post(
    '/pair/redeem',
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_429_TOO_MANY_REQUESTS,
    ),
)
async def redeem_pairing_code(
    redemption: RedeemRequest,
    caregiver: CurrentCaregiver,
    session: SessionDependency,
    rate_limits: RateLimitsDependency,
    client_address: ClientAddress,
) -> RedeemResponse:
    """Link the caregiver to the elder who shows the code.

    Raises:
        HTTPException: with status 404 if the code is not valid, or 409 if the elder already has
            three caregivers.
        RateLimitExceeded: after too many failed attempts.
    """
    profile_key = str(caregiver.id)
    rate_limits.redeem_attempts.start(profile_key, client_address)
    elder = await _use_code(session, redemption.code)
    pairing_id = await _link(session, elder.id, caregiver.id)
    await session.commit()
    rate_limits.redeem_attempts.succeed(profile_key, client_address)
    logger.info('Linked caregiver %s to elder %s', caregiver.id, elder.id)
    return RedeemResponse(
        pairing_id=pairing_id, elder=LinkedProfile(id=elder.id, display_name=elder.display_name)
    )


def _describe_pairing(
    pairing: Pairing, other: Profile, last_active: LastActive | None
) -> PairingItem:
    """Return a pairing with the last active time, which only the caregiver gets (FR-9.2)."""
    item = PairingItem(
        id=pairing.id,
        profile=LinkedProfile(id=other.id, display_name=other.display_name),
        paired_at=pairing.paired_at,
        last_active=None,
        last_checked_at=pairing.last_checked_at,
    )
    if last_active is not None and other.role == Role.ELDER:
        item.last_active = LastActiveItem(
            at=last_active.last_active_at, reported_at=last_active.reported_at
        )
    return item


@router.get(
    '/pairings',
    responses=error_responses(status.HTTP_401_UNAUTHORIZED),
)
async def list_pairings(profile: CurrentProfile, session: SessionDependency) -> PairingsResponse:
    """List the caregivers of an elder, or the elders of a caregiver."""
    own_column, other_column = Pairing.elder_id, Pairing.caregiver_id
    if profile.role == Role.CAREGIVER:
        own_column, other_column = other_column, own_column
    rows = await session.execute(
        select(Pairing, Profile, LastActive)
        .join(Profile, Profile.id == other_column)
        .outerjoin(LastActive, LastActive.elder_id == Pairing.elder_id)
        .where(own_column == profile.id)
        .order_by(Pairing.paired_at, Pairing.id)
    )
    return PairingsResponse(
        pairings=[
            _describe_pairing(pairing, other, last_active) for pairing, other, last_active in rows
        ]
    )
