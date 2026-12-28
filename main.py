"""Application entry point for the kinsync-api FastAPI service.

Run locally with:
    uvicorn main:app --reload

In production the app is served by uvicorn under a systemd service, fronted
by Caddy for TLS termination (see the deploy-api runbook in kinsync-docs and deploy/).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from internal.check_ins import router as check_ins_router
from internal.config import get_settings
from internal.database import create_engine, create_session_factory
from internal.devices import router as devices_router
from internal.health import router as health_router
from internal.logging_config import configure_logging
from internal.pairing import router as pairing_router
from internal.rate_limit import RateLimits


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Initialize and dispose of shared resources for the app's lifetime."""
    settings = get_settings()
    configure_logging(settings.log_level)
    fastapi_app.state.db_engine = create_engine(settings)
    fastapi_app.state.session_factory = create_session_factory(fastapi_app.state.db_engine)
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
    return fastapi_app


app = create_app()
