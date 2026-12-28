"""Helpers for changing data that belongs to one profile."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.models import Profile


async def lock_profile(session: AsyncSession, profile_id: UUID) -> Profile | None:
    """Lock a profile row until the transaction ends; None if it no longer exists."""
    profile: Profile | None = await session.scalar(
        select(Profile).where(Profile.id == profile_id).with_for_update()
    )
    return profile
