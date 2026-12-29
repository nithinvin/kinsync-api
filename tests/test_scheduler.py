"""Tests for internal.scheduler."""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pytest

from internal import scheduler
from internal.scheduler import START_DELAY_SECONDS, EscalationScheduler, run_in_background

SESSION_FACTORY: Any = object()
SENDER: Any = object()


@pytest.fixture(name='steps')
def fixture_steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the steps of the scheduler instead of running them."""
    steps: list[str] = []

    async def _open(*_args: object) -> None:
        steps.append('alerts')

    async def _send(*_args: object) -> None:
        steps.append('pushes')

    monkeypatch.setattr(scheduler, 'open_missed_alerts', _open)
    monkeypatch.setattr(scheduler, 'send_due_pushes', _send)
    return steps


def test_alerts_wait_after_a_service_start(steps: list[str]) -> None:
    """Edge case: pushes go out at once, new alerts only after exactly 15 minutes."""
    times = iter([100.0, 100.0 + START_DELAY_SECONDS - 1, 100.0 + START_DELAY_SECONDS])
    escalation_scheduler = EscalationScheduler(SESSION_FACTORY, SENDER, clock=lambda: next(times))

    asyncio.run(escalation_scheduler.check())
    assert steps == ['pushes']

    asyncio.run(escalation_scheduler.check())
    assert steps == ['pushes', 'alerts', 'pushes']


def test_alerts_are_created_without_a_push_key(steps: list[str]) -> None:
    """Edge case: caregivers still see alerts in the app when pushes are not configured."""
    times = iter([0.0, float(START_DELAY_SECONDS)])
    escalation_scheduler = EscalationScheduler(SESSION_FACTORY, None, clock=lambda: next(times))

    asyncio.run(escalation_scheduler.check())

    assert steps == ['alerts']


def _run_until(condition: Callable[[], bool], escalation_scheduler: EscalationScheduler) -> None:
    """Run the scheduler in the background until the condition is met."""

    async def _run() -> None:
        async with asyncio.timeout(5), run_in_background(escalation_scheduler):
            while not condition():
                await asyncio.sleep(0.001)

    asyncio.run(_run())


def test_scheduler_survives_any_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Error path: a failed check is logged and the next one still runs."""
    monkeypatch.setattr(scheduler, 'CHECK_INTERVAL_SECONDS', 0)
    escalation_scheduler = EscalationScheduler(SESSION_FACTORY, None)
    checks: list[int] = []

    async def _failing_check() -> None:
        checks.append(1)
        raise KeyError('unexpected')

    monkeypatch.setattr(escalation_scheduler, 'check', _failing_check)

    with caplog.at_level(logging.ERROR):
        _run_until(lambda: len(checks) >= 3, escalation_scheduler)

    assert 'Escalation check failed' in caplog.text


def test_scheduler_stops_with_the_service(
    monkeypatch: pytest.MonkeyPatch, steps: list[str]
) -> None:
    """Happy path: checks repeat while the service runs, and none runs afterwards."""
    monkeypatch.setattr(scheduler, 'CHECK_INTERVAL_SECONDS', 0)

    _run_until(lambda: len(steps) >= 4, EscalationScheduler(SESSION_FACTORY, SENDER))

    assert set(steps) == {'pushes'}
