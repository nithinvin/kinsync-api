"""Tests for internal.pairing."""

import asyncio
import os
from collections.abc import Iterator
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal import pairing
from internal.models import Pairing, PairingCode, Profile, utc_now
from tests.conftest import Register, RunStatement

Headers = dict[str, str]

needs_postgresql = pytest.mark.skipif(
    not os.environ.get('TEST_DATABASE_URL', '').startswith('postgresql'),
    reason='SQLite has no row locks',
)


def _create_code(client: TestClient, elder: Headers) -> str:
    """Let the elder create a pairing code."""
    response = client.post('/pair', headers=elder)
    assert response.status_code == 201
    code: str = response.json()['code']
    return code


def _redeem(client: TestClient, caregiver: Headers, code: str) -> httpx.Response:
    """Let the caregiver enter a code."""
    response: httpx.Response = client.post('/pair/redeem', headers=caregiver, json={'code': code})
    return response


def _use_codes(monkeypatch: pytest.MonkeyPatch, *codes: str) -> None:
    """Replace the random codes by the given ones."""
    remaining: Iterator[str] = iter(codes)
    monkeypatch.setattr(pairing, '_generate_code', lambda: next(remaining))


def _move_clock(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Let the pairing module see a later time."""
    monkeypatch.setattr(pairing, 'utc_now', lambda: utc_now() + delta)


def test_pairing_links_both_profiles(client: TestClient, register: Register) -> None:
    """Happy path (AC-1): after redeeming the code, both sides see the pairing."""
    elder = register('elder', 'Amma')
    caregiver = register('caregiver', 'Priya')

    code_response = client.post('/pair', headers=elder)
    redeem_response = _redeem(client, caregiver, code_response.json()['code'])

    lifetime = datetime.fromisoformat(code_response.json()['expires_at']) - utc_now()
    assert timedelta(minutes=9) < lifetime <= timedelta(minutes=10)
    assert code_response.json()['expires_at'].endswith('Z')
    assert redeem_response.status_code == 200
    assert redeem_response.json()['elder']['display_name'] == 'Amma'
    seen_by_elder = client.get('/pairings', headers=elder).json()['pairings']
    seen_by_caregiver = client.get('/pairings', headers=caregiver).json()['pairings']
    assert [item['profile']['display_name'] for item in seen_by_elder] == ['Priya']
    assert [item['profile'] for item in seen_by_caregiver] == [redeem_response.json()['elder']]
    assert seen_by_elder[0]['id'] == redeem_response.json()['pairing_id']
    assert seen_by_elder[0]['paired_at'].endswith('Z')


def test_pairings_are_empty_and_private(client: TestClient, register: Register) -> None:
    """Edge case: a profile without pairings gets an empty list, not those of others."""
    _redeem(client, register('caregiver'), _create_code(client, register('elder')))

    for role in ('elder', 'caregiver'):
        response = client.get('/pairings', headers=register(role))
        assert response.status_code == 200
        assert response.json() == {'pairings': []}


def test_code_works_only_once(client: TestClient, register: Register) -> None:
    """Error path: a used code gets the same answer as a wrong one."""
    code = _create_code(client, register('elder'))
    assert _redeem(client, register('caregiver'), code).status_code == 200

    response = _redeem(client, register('caregiver'), code)

    assert response.status_code == 404
    assert response.json() == {'detail': 'Pairing code is not valid'}


def test_new_code_replaces_previous_one(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: only the latest code of an elder works; leading zeros are kept."""
    _use_codes(monkeypatch, '111111', '000042')
    elder = register('elder')
    old_code = _create_code(client, elder)
    new_code = _create_code(client, elder)

    assert _redeem(client, register('caregiver'), old_code).status_code == 404
    assert new_code == '000042'
    assert _redeem(client, register('caregiver'), new_code).status_code == 200


def test_code_expires_after_ten_minutes(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Error path: an expired code gets the same answer as a wrong one."""
    code = _create_code(client, register('elder'))
    _move_clock(monkeypatch, timedelta(minutes=10))

    response = _redeem(client, register('caregiver'), code)

    assert response.status_code == 404
    assert response.json() == {'detail': 'Pairing code is not valid'}


def test_code_that_ends_while_waiting_for_the_lock_is_refused(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: a code is checked again after the elder's profile is locked."""
    code = _create_code(client, register('elder'))
    lock_profile = pairing._lock_profile  # pylint: disable=protected-access

    async def _lock_slowly(session: AsyncSession, profile_id: UUID) -> Profile | None:
        profile = await lock_profile(session, profile_id)
        await session.execute(delete(PairingCode))
        return profile

    monkeypatch.setattr(pairing, '_lock_profile', _lock_slowly)

    assert _redeem(client, register('caregiver'), code).status_code == 404


def test_code_collision_is_resolved(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: a code shown by another elder is not given out twice."""
    _use_codes(monkeypatch, '111111', '111111', '222222')

    assert _create_code(client, register('elder', 'Amma')) == '111111'
    assert _create_code(client, register('elder', 'Appa')) == '222222'
    response = _redeem(client, register('caregiver'), '111111')
    assert response.json()['elder']['display_name'] == 'Amma'


def test_failed_code_creation_keeps_previous_code(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Error path: if no free code is found, the answer is 503 and nothing changes."""
    _use_codes(monkeypatch, '111111', '222222', *['111111'] * 5)
    _create_code(client, register('elder', 'Amma'))
    elder = register('elder', 'Appa')
    _create_code(client, elder)

    assert client.post('/pair', headers=elder).status_code == 503
    response = _redeem(client, register('caregiver'), '222222')
    assert response.json()['elder']['display_name'] == 'Appa'


def test_expired_code_of_another_elder_is_reused(
    client: TestClient,
    register: Register,
    run_statement: RunStatement,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge case: an expired code does not block the same code for another elder."""
    _use_codes(monkeypatch, '111111', '111111')
    _create_code(client, register('elder'))
    _move_clock(monkeypatch, timedelta(minutes=11))

    assert _create_code(client, register('elder')) == '111111'
    assert len(run_statement(select(PairingCode.code))) == 1


def test_at_most_three_caregivers(client: TestClient, register: Register) -> None:
    """Error path (FR-1.4): a fourth caregiver cannot be linked."""
    elder = register('elder')
    for _ in range(3):
        response = _redeem(client, register('caregiver'), _create_code(client, elder))
        assert response.status_code == 200

    assert client.post('/pair', headers=elder).status_code == 409


def test_redeem_is_refused_when_limit_was_reached_meanwhile(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: the limit is checked again when the code is redeemed."""
    elder = register('elder')
    _redeem(client, register('caregiver'), _create_code(client, elder))
    code = _create_code(client, elder)
    monkeypatch.setattr(pairing, 'MAX_CAREGIVERS_PER_ELDER', 1)

    assert _redeem(client, register('caregiver'), code).status_code == 409


def test_redeem_again_returns_existing_pairing(client: TestClient, register: Register) -> None:
    """Edge case: a caregiver who is already linked gets the same pairing."""
    elder = register('elder')
    caregiver = register('caregiver')

    first = _redeem(client, caregiver, _create_code(client, elder))
    second = _redeem(client, caregiver, _create_code(client, elder))

    assert second.status_code == 200
    assert second.json() == first.json()


def test_one_caregiver_can_have_several_elders(client: TestClient, register: Register) -> None:
    """Happy path: a caregiver sees every linked elder."""
    caregiver = register('caregiver')
    for name in ('Amma', 'Appa'):
        _redeem(client, caregiver, _create_code(client, register('elder', name)))

    pairings = client.get('/pairings', headers=caregiver).json()['pairings']

    assert {item['profile']['display_name'] for item in pairings} == {'Amma', 'Appa'}


def test_roles_are_enforced(client: TestClient, register: Register) -> None:
    """Error path: a caregiver cannot show a code and an elder cannot redeem one."""
    assert client.post('/pair', headers=register('caregiver')).status_code == 403
    assert _redeem(client, register('elder'), '123456').status_code == 403


def test_pairing_needs_a_token(client: TestClient) -> None:
    """Error path: both endpoints refuse callers without a token."""
    assert client.post('/pair').status_code == 401
    assert client.post('/pair/redeem', json={'code': '123456'}).status_code == 401


@pytest.mark.parametrize(
    'request_body',
    [
        {},
        {'code': ''},
        {'code': '12345'},
        {'code': '1234567'},
        {'code': '12345a'},
        {'code': '123456\n'},
        {'code': '१२३४५६'},
        {'code': 123456},
        {'code': '123456', 'name': 'Priya'},
    ],
)
def test_redeem_rejects_malformed_code(
    client: TestClient, register: Register, request_body: dict[str, object]
) -> None:
    """Malformed input: anything but six ASCII digits gets 422."""
    response = client.post('/pair/redeem', headers=register('caregiver'), json=request_body)

    assert response.status_code == 422


def test_redeem_is_limited_after_five_failures(
    client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Error path: after five wrong codes even the right one is refused; others can go on."""
    _use_codes(monkeypatch, '111111')
    code = _create_code(client, register('elder'))
    caregiver = register('caregiver')
    for _ in range(5):
        assert _redeem(client, caregiver, '999999').status_code == 404

    response = _redeem(client, caregiver, code)

    assert response.status_code == 429
    assert 800 < int(response.headers['Retry-After']) <= 900
    assert _redeem(client, register('caregiver'), code).status_code == 200


def test_successful_redeems_do_not_count_as_failures(
    client: TestClient, register: Register
) -> None:
    """Edge case: a caregiver can link more elders than the number of allowed failures."""
    caregiver = register('caregiver')

    for _ in range(6):
        response = _redeem(client, caregiver, _create_code(client, register('elder')))
        assert response.status_code == 200


async def _send_parallel(app: FastAPI, requests: list[tuple[Headers, str]]) -> list[int]:
    """Redeem all codes at the same time and return the status codes."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            responses = await asyncio.gather(
                *(
                    client.post('/pair/redeem', headers=headers, json={'code': code})
                    for headers, code in requests
                )
            )
    return [response.status_code for response in responses]


@needs_postgresql
def test_parallel_redeems_use_a_code_once(
    app: FastAPI, client: TestClient, register: Register, run_statement: RunStatement
) -> None:
    """Edge case: of several simultaneous attempts with one code, exactly one succeeds."""
    code = _create_code(client, register('elder'))
    requests = [(register('caregiver'), code) for _ in range(8)]

    statuses = asyncio.run(_send_parallel(app, requests))

    assert sorted(statuses) == [200] + [404] * 7
    assert len(run_statement(select(Pairing.id))) == 1


def test_parallel_guesses_stay_within_the_limit(
    app: FastAPI, client: TestClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: simultaneous guesses cannot get past the limit of five."""
    _use_codes(monkeypatch, '111111')
    _create_code(client, register('elder'))
    caregiver = register('caregiver')

    statuses = asyncio.run(_send_parallel(app, [(caregiver, '999999')] * 10))

    assert sorted(statuses) == [404] * 5 + [429] * 5
