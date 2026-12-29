"""Runs the escalation every minute inside the API process.

The service runs as a single worker, so there is exactly one scheduler.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress

from internal.escalation import SessionFactory, open_missed_alerts, send_due_pushes
from internal.push import PushSender

CHECK_INTERVAL_SECONDS = 60
# Phones get this long to deliver heartbeats that failed while the service was down.
START_DELAY_SECONDS = 15 * 60

logger = logging.getLogger(__name__)


class EscalationScheduler:
    """Looks for missed deadlines and unsent pushes until it is cancelled."""

    def __init__(
        self,
        session_factory: SessionFactory,
        sender: PushSender | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._sender = sender
        self._clock = clock
        self._first_alert_at = clock() + START_DELAY_SECONDS

    async def run(self) -> None:
        """Check once a minute, for as long as the service runs."""
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self.check()
            # Any error must leave the loop running: a stopped scheduler would mean that no family
            # is ever alerted again, without anybody noticing.
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception('Escalation check failed, trying again in a minute')

    async def check(self) -> None:
        """Open alerts once the start delay is over, then send what is due."""
        if self._clock() >= self._first_alert_at:
            await open_missed_alerts(self._session_factory)
        if self._sender is not None:
            await send_due_pushes(self._session_factory, self._sender)


@asynccontextmanager
async def run_in_background(scheduler: EscalationScheduler) -> AsyncIterator[None]:
    """Keep the scheduler running for the duration of the context."""
    task = asyncio.create_task(scheduler.run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
