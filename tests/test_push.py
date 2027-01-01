"""Tests for internal.push with a faked HTTP session; nothing is sent to Google."""

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth.exceptions import RefreshError

from internal.push import (
    AlertPush,
    FcmSender,
    PushConfigurationError,
    PushError,
    UnregisteredTokenError,
    create_push_sender,
)

ALERT_ID = '6f3c0f0e-0000-4000-8000-000000000001'
PUSH = AlertPush(
    alert_id=UUID(ALERT_ID),
    alert_type='no_activity',
    created_at='2027-01-21T03:15:40Z',
    elder_name='அம்மா',
)


class FakeSession(requests.Session):
    """Answers every request with the given status and body, or raises the given error."""

    def __init__(self, status: int = 200, body: str = '{}', error: Exception | None = None):
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._status = status
        self._body = body
        self._error = error

    def post(self, url: Any, *_args: Any, **kwargs: Any) -> requests.Response:
        """Record the request."""
        self.calls.append((url, kwargs))
        if self._error is not None:
            raise self._error
        response = requests.Response()
        response.status_code = self._status
        response._content = self._body.encode()  # pylint: disable=protected-access
        return response


def _send(session: FakeSession) -> None:
    """Send the example push."""
    asyncio.run(FcmSender(session, 'kinsync-test').send('phone:token', PUSH))


def _error_body(error_code: str) -> str:
    """Return an error in the shape documented for the HTTP v1 API."""
    detail = {
        '@type': 'type.googleapis.com/google.firebase.fcm.v1.FcmError',
        'errorCode': error_code,
    }
    return json.dumps({'error': {'code': 0, 'message': 'text', 'details': [{}, detail]}})


def test_push_has_the_agreed_content() -> None:
    """Happy path: api-contract.md section 5, with a time limit for the request."""
    session = FakeSession()

    _send(session)

    url, request = session.calls[0]
    assert url == 'https://fcm.googleapis.com/v1/projects/kinsync-test/messages:send'
    assert request['timeout'] == 10
    assert request['json'] == {
        'message': {
            'token': 'phone:token',
            'notification': {
                'title': 'No sign of activity from அம்மா',
                'body': 'KinSync expected activity by now. Please check on them.',
            },
            'data': {
                'alert_id': ALERT_ID,
                'alert_type': 'no_activity',
                'created_at': '2027-01-21T03:15:40Z',
            },
            'android': {
                'priority': 'HIGH',
                'notification': {'channel_id': 'family_alerts', 'tag': ALERT_ID},
            },
        }
    }


def test_last_active_request_is_silent() -> None:
    """Happy path: no text, no name and no time; only what the app needs to answer."""
    session = FakeSession()

    asyncio.run(FcmSender(session, 'kinsync-test').request_last_active('phone:token'))

    assert session.calls[0][1]['json'] == {
        'message': {
            'token': 'phone:token',
            'data': {'type': 'last_active_request'},
            'android': {'priority': 'HIGH', 'ttl': '300s'},
        }
    }


def test_unregistered_token_is_recognised() -> None:
    """Error path: the app was removed from the phone."""
    with pytest.raises(UnregisteredTokenError):
        _send(FakeSession(404, _error_body('UNREGISTERED')))


@pytest.mark.parametrize(
    ('status', 'body', 'expected'),
    [
        (400, _error_body('INVALID_ARGUMENT'), '400 (INVALID_ARGUMENT)'),
        (429, _error_body('QUOTA_EXCEEDED'), '429 (QUOTA_EXCEEDED)'),
        (404, '{"error": {"code": 404}}', '404 (None)'),
        (404, '{"error": {"details": "text"}}', '404 (None)'),
        (404, '{"error": {"details": ["text", {"errorCode": 5}]}}', '404 (None)'),
        (404, '{"error": "text"}', '404 (None)'),
        (502, '[]', '502 (None)'),
        (502, '<html>', '502 (None)'),
        (503, '', '503 (None)'),
    ],
)
def test_other_errors_can_be_tried_again(status: int, body: str, expected: str) -> None:
    """Malformed input: any other answer is a normal failure, never an unregistered token."""
    with pytest.raises(PushError) as error:
        _send(FakeSession(status, body))

    assert not isinstance(error.value, UnregisteredTokenError)
    assert expected in str(error.value)
    assert 'phone:token' not in str(error.value)


@pytest.mark.parametrize('error', [requests.Timeout('slow'), RefreshError('refused')])
def test_unreachable_service_can_be_tried_again(error: Exception) -> None:
    """Error path: no network, or Google refuses the key."""
    with pytest.raises(PushError, match=type(error).__name__):
        _send(FakeSession(error=error))


def _write_key(path: Path, **changes: object) -> Path:
    """Write a service-account key that was made up for this test."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key = {
        'type': 'service_account',
        'project_id': 'kinsync-test',
        'private_key': pem.decode(),
        'client_email': 'push@example.com',
        'token_uri': 'https://oauth2.googleapis.com/token',
    }
    path.write_text(json.dumps(key | changes), encoding='utf-8')
    return path


def test_sender_is_optional() -> None:
    """Edge case: without a key file the service runs, but sends no pushes."""
    assert create_push_sender(None) is None


def test_sender_is_created_from_a_key_file(tmp_path: Path) -> None:
    """Happy path: a complete key is accepted without contacting Google."""
    assert isinstance(create_push_sender(_write_key(tmp_path / 'key.json')), FcmSender)


@pytest.mark.parametrize('content', ['', '{', '[]', '{}', '5', '{"type": "service_account"}'])
def test_unusable_key_file_stops_the_start(tmp_path: Path, content: str) -> None:
    """Malformed input: a broken key is reported at startup."""
    path = tmp_path / 'key.json'
    path.write_text(content, encoding='utf-8')

    with pytest.raises(PushConfigurationError):
        create_push_sender(path)


def test_broken_private_key_is_not_quoted(tmp_path: Path) -> None:
    """Error path: the message must not contain parts of the key."""
    path = _write_key(tmp_path / 'key.json', private_key='very secret text')

    with pytest.raises(PushConfigurationError) as error:
        create_push_sender(path)

    assert 'secret' not in str(error.value)
