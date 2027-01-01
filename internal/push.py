"""Push messages to phones through Firebase Cloud Messaging (HTTP v1 API)."""

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

SEND_URL = 'https://fcm.googleapis.com/v1/projects/{project_id}/messages:send'
MESSAGING_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
REQUEST_TIMEOUT_SECONDS = 10
UNREGISTERED_ERROR_CODE = 'UNREGISTERED'

# The caregiver app creates this notification channel (kinsync-docs api-contract.md, section 5).
ANDROID_CHANNEL_ID = 'family_alerts'

# After this time another check is allowed, so an older one need not be delivered any more.
LAST_ACTIVE_REQUEST_LIFETIME = '300s'

logger = logging.getLogger(__name__)


class PushConfigurationError(RuntimeError):
    """Raised at startup when the service-account key cannot be used."""


class PushError(RuntimeError):
    """Raised when a push was not accepted; it can be tried again later."""


class UnregisteredTokenError(PushError):
    """Raised when the app install behind a push token no longer exists."""


@dataclass(frozen=True)
class AlertPush:
    """The minimal alert context that leaves the backend (FR-5.2)."""

    alert_id: UUID
    alert_type: str
    created_at: str
    elder_name: str


class PushSender(Protocol):  # pylint: disable=too-few-public-methods
    """Delivers a push to one phone."""

    async def send(self, fcm_token: str, push: AlertPush) -> None:
        """Send the push.

        Raises:
            UnregisteredTokenError: if the token can never be used again.
            PushError: if the push was not accepted for another reason.
        """


class LastActiveRequester(Protocol):  # pylint: disable=too-few-public-methods
    """Asks an elder's phone to report when it was last used."""

    async def request_last_active(self, fcm_token: str) -> None:
        """Send the silent push.

        Raises:
            UnregisteredTokenError: if the token can never be used again.
            PushError: if the push was not accepted for another reason.
        """


def _build_message(fcm_token: str, push: AlertPush) -> dict[str, object]:
    """Return the request body; the tag lets a repeated push replace the first one."""
    alert_id = str(push.alert_id)
    return {
        'message': {
            'token': fcm_token,
            'notification': {
                'title': f'No sign of activity from {push.elder_name}',
                'body': 'KinSync expected activity by now. Please check on them.',
            },
            'data': {
                'alert_id': alert_id,
                'alert_type': push.alert_type,
                'created_at': push.created_at,
            },
            'android': {
                'priority': 'HIGH',
                'notification': {'channel_id': ANDROID_CHANNEL_ID, 'tag': alert_id},
            },
        }
    }


def _build_last_active_request(fcm_token: str) -> dict[str, object]:
    """Return the request body of a push that shows nothing and carries no personal data."""
    return {
        'message': {
            'token': fcm_token,
            'data': {'type': 'last_active_request'},
            'android': {'priority': 'HIGH', 'ttl': LAST_ACTIVE_REQUEST_LIFETIME},
        }
    }


def _read_error_code(response: requests.Response) -> str | None:
    """Return the FCM error code from an error response, or None if there is none."""
    try:
        body = response.json()
    except requests.JSONDecodeError:
        return None
    error = body.get('error') if isinstance(body, dict) else None
    details = error.get('details') if isinstance(error, dict) else None
    for detail in details if isinstance(details, list) else []:
        if isinstance(detail, dict) and isinstance(detail.get('errorCode'), str):
            return str(detail['errorCode'])
    return None


class FcmSender:
    """Sends pushes with the credentials of a Firebase service account."""

    def __init__(self, session: requests.Session, project_id: str) -> None:
        self._session = session
        self._url = SEND_URL.format(project_id=project_id)

    async def send(self, fcm_token: str, push: AlertPush) -> None:
        """Send the push without blocking the event loop.

        Raises:
            UnregisteredTokenError: if the app was removed from the phone.
            PushError: if FCM could not be reached or refused the push.
        """
        await asyncio.to_thread(self._post, _build_message(fcm_token, push))

    async def request_last_active(self, fcm_token: str) -> None:
        """Send the silent push to an elder's phone without blocking the event loop.

        Raises:
            UnregisteredTokenError: if the app was removed from the phone.
            PushError: if FCM could not be reached or refused the push.
        """
        await asyncio.to_thread(self._post, _build_last_active_request(fcm_token))

    def _post(self, message: dict[str, object]) -> None:
        """Post one message and check the answer.

        Raises:
            UnregisteredTokenError: if the app was removed from the phone.
            PushError: if FCM could not be reached or refused the push.
        """
        try:
            response = self._session.post(self._url, json=message, timeout=REQUEST_TIMEOUT_SECONDS)
        except (requests.RequestException, GoogleAuthError) as exc:
            raise PushError(f'FCM could not be reached: {type(exc).__name__}') from exc
        if response.ok:
            return
        error_code = _read_error_code(response)
        if error_code == UNREGISTERED_ERROR_CODE:
            raise UnregisteredTokenError('The push token is no longer registered')
        raise PushError(f'FCM answered {response.status_code} ({error_code})')


def create_push_sender(credentials_file: Path | None) -> FcmSender | None:
    """Build the sender from a service-account key file; None if no file is configured.

    Raises:
        PushConfigurationError: if the file is not a valid service-account key.
    """
    if credentials_file is None:
        logger.warning('FCM_CREDENTIALS_FILE is not set, so no push notifications are sent')
        return None
    try:
        key = json.loads(credentials_file.read_text(encoding='utf-8'))
        credentials = service_account.Credentials.from_service_account_info(
            key, scopes=[MESSAGING_SCOPE]
        )
        project_id = key['project_id']
    except (OSError, ValueError, KeyError, TypeError, AttributeError, GoogleAuthError) as exc:
        # The cause is left out of the message because it could quote parts of the key.
        raise PushConfigurationError(
            f'FCM_CREDENTIALS_FILE is not a usable service-account key: {type(exc).__name__}'
        ) from None
    return FcmSender(AuthorizedSession(credentials), project_id)
