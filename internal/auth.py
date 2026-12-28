"""Device tokens and the checks that protect every endpoint except registration."""

import hashlib
import secrets
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from internal.database import SessionDependency
from internal.models import Device, Profile, Role

TOKEN_BYTES = 32

_bearer_scheme = HTTPBearer(auto_error=False, description='Token from /devices/register')


def create_device_token() -> str:
    """Return a new random 256-bit token in URL-safe text form."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_device_token(token: str) -> str:
    """Return the SHA-256 hash under which a token is stored.

    A fast hash is safe here because the token is long and random, unlike a password.
    """
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def invalid_token_error() -> HTTPException:
    """Return the error for a token that is missing, unknown or deleted."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail='Invalid or missing device token',
        headers={'WWW-Authenticate': 'Bearer'},
    )


async def get_current_profile(
    session: SessionDependency,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> Profile:
    """Return the profile that the bearer token belongs to.

    Raises:
        HTTPException: with status 401 if the token is missing, unknown or deleted.
    """
    profile = None
    if credentials is not None:
        profile = await session.scalar(
            select(Profile)
            .join(Device, Device.profile_id == Profile.id)
            .where(Device.token_hash == hash_device_token(credentials.credentials))
        )
    if profile is None:
        raise invalid_token_error()
    return profile


CurrentProfile = Annotated[Profile, Depends(get_current_profile)]


def require_role(role: Role) -> Callable[[Profile], Profile]:
    """Build a dependency that lets only profiles with the given role pass."""

    def check_role(profile: CurrentProfile) -> Profile:
        if profile.role != role:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f'Only available to the role {role}',
            )
        return profile

    return check_role


CurrentElder = Annotated[Profile, Depends(require_role(Role.ELDER))]
CurrentCaregiver = Annotated[Profile, Depends(require_role(Role.CAREGIVER))]
