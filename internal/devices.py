"""Device registration, push tokens and withdrawal."""

import logging
import unicodedata
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, status
from pydantic import AfterValidator, BaseModel, StringConstraints
from sqlalchemy import delete, update

from internal.auth import CurrentProfile, create_device_token, hash_device_token
from internal.database import SessionDependency
from internal.models import DISPLAY_NAME_MAX_LENGTH, Device, Profile, Role
from internal.rate_limit import ClientAddress, RateLimitsDependency
from internal.schemas import StrictRequest, error_responses

FCM_TOKEN_MAX_LENGTH = 4096

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/devices', tags=['devices'])


def _reject_control_characters(value: str) -> str:
    """Refuse characters such as NUL or line breaks, which do not belong in a name.

    Raises:
        ValueError: if the value contains a control character.
    """
    if any(unicodedata.category(character) == 'Cc' for character in value):
        raise ValueError('must not contain control characters')
    return value


DisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=DISPLAY_NAME_MAX_LENGTH),
    AfterValidator(_reject_control_characters),
]
FcmToken = Annotated[
    str, StringConstraints(max_length=FCM_TOKEN_MAX_LENGTH, pattern=r'^[\x21-\x7E]+$')
]


class RegisterRequest(StrictRequest):
    """Details of the person who uses this app install."""

    role: Role
    display_name: DisplayName
    fcm_token: FcmToken | None = None


class PushTokenRequest(StrictRequest):
    """The current push token of this app install."""

    fcm_token: FcmToken


class RegisterResponse(BaseModel):
    """The new profile and its token, which is shown only once."""

    profile_id: UUID
    role: Role
    token: str


@router.post(
    '/register',
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(status.HTTP_429_TOO_MANY_REQUESTS),
)
async def register_device(
    registration: RegisterRequest,
    session: SessionDependency,
    rate_limits: RateLimitsDependency,
    client_address: ClientAddress,
) -> RegisterResponse:
    """Create a profile for this phone and issue its device token.

    Raises:
        RateLimitExceeded: if too many profiles were created from the caller's address.
    """
    rate_limits.registrations.acquire(client_address)
    token = create_device_token()
    profile = Profile(role=registration.role, display_name=registration.display_name)
    session.add(profile)
    await session.flush()
    session.add(
        Device(
            profile_id=profile.id,
            token_hash=hash_device_token(token),
            fcm_token=registration.fcm_token,
        )
    )
    await session.commit()
    logger.info('Registered profile %s as %s', profile.id, registration.role)
    return RegisterResponse(profile_id=profile.id, role=registration.role, token=token)


@router.put(
    '/me/push-token',
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED),
)
async def replace_push_token(
    push_token: PushTokenRequest, profile: CurrentProfile, session: SessionDependency
) -> None:
    """Store the token under which Firebase reaches this phone (FR-5.1)."""
    await session.execute(
        update(Device).where(Device.profile_id == profile.id).values(fcm_token=push_token.fcm_token)
    )
    await session.commit()
    logger.info('Replaced the push token of profile %s', profile.id)


@router.delete(
    '/me',
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED),
)
async def withdraw_device(profile: CurrentProfile, session: SessionDependency) -> None:
    """Delete the caller's profile; the database deletes everything linked to it (FR-7.3)."""
    await session.execute(delete(Profile).where(Profile.id == profile.id))
    await session.commit()
    logger.info('Deleted profile %s', profile.id)
