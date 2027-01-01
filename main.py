"""Application entry point for the kinsync-api FastAPI service.

Run locally with:
    uvicorn main:app --reload

In production the app is served by uvicorn under a systemd service, fronted
by Caddy for TLS termination (see the deploy-api runbook in kinsync-docs and deploy/).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from internal.alerts import router as alerts_router
from internal.check_ins import router as check_ins_router
from internal.config import get_settings
from internal.database import create_engine, create_session_factory
from internal.devices import router as devices_router
from internal.health import router as health_router
from internal.last_active import router as last_active_router
from internal.logging_config import configure_logging
from internal.pairing import router as pairing_router
from internal.push import create_push_sender
from internal.rate_limit import RateLimits
from internal.scheduler import EscalationScheduler, run_in_background


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Initialize and dispose of shared resources for the app's lifetime."""
    settings = get_settings()
    configure_logging(settings.log_level)
    push_sender = create_push_sender(settings.fcm_credentials_file)
    fastapi_app.state.db_engine = create_engine(settings)
    fastapi_app.state.session_factory = create_session_factory(fastapi_app.state.db_engine)
    fastapi_app.state.push_sender = push_sender
    scheduler = EscalationScheduler(fastapi_app.state.session_factory, push_sender)
    async with run_in_background(scheduler):
        yield
    await fastapi_app.state.db_engine.dispose()


def create_app() -> FastAPI:
    """Factory that builds the configured FastAPI application."""
    fastapi_app = FastAPI(title='KinSync API', lifespan=lifespan)
    fastapi_app.state.rate_limits = RateLimits()
    fastapi_app.include_router(health_router)
    fastapi_app.include_router(devices_router)
    fastapi_app.include_router(pairing_router)
    fastapi_app.include_router(check_ins_router)
    fastapi_app.include_router(last_active_router)
    fastapi_app.include_router(alerts_router)
    return fastapi_app


app = create_app()
