"""Helpers for changing data that belongs to one profile."""

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from internal.models import Device, Profile


async def lock_profile(session: AsyncSession, profile_id: UUID) -> Profile | None:
    """Lock a profile row until the transaction ends; None if it no longer exists."""
    profile: Profile | None = await session.scalar(
        select(Profile).where(Profile.id == profile_id).with_for_update()
    )
    return profile


async def forget_push_token(session: AsyncSession, profile_id: UUID, fcm_token: str) -> None:
    """Delete an unregistered token, unless the app has sent a new one in the meantime."""
    await session.execute(
        update(Device)
        .where(Device.profile_id == profile_id, Device.fcm_token == fcm_token)
        .values(fcm_token=None)
    )
    await session.commit()
