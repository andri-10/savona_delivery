import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute

from app import __version__
from app.core import health
from app.core.config import get_settings
from app.core.db import dispose_engine
from app.core.errors import ErrorOut, install_error_handlers
from app.core.logging import configure_logging
from app.core.pg_listen import PgListener, asyncpg_dsn
from app.core.stream_hub import STREAM_CHANNEL, StreamHub
from app.modules.customers import router as customers
from app.modules.energy import router as energy
from app.modules.fleet import router as fleet
from app.modules.identity import router as identity
from app.modules.logistics import router as logistics
from app.modules.notifications import router as notifications
from app.modules.parcels import router as parcels
from app.modules.planning import router as planning

API_PREFIX = "/api/v1"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # LISTEN app_events → wake the open SSE streams of this process (domain-events skill).
    hub: StreamHub = app.state.stream_hub
    stop = asyncio.Event()
    listener = PgListener(
        asyncpg_dsn(get_settings().database_url), {STREAM_CHANNEL: hub.wake}, on_connect=hub.wake
    )
    task = asyncio.create_task(listener.run(stop), name="stream-listener")
    try:
        yield
    finally:
        hub.close()
        stop.set()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(task, timeout=10)
        await dispose_engine()


def build_api_router() -> APIRouter:
    api = APIRouter(prefix=API_PREFIX)
    api.include_router(health.router)
    api.include_router(health.admin_router)
    for module in (
        identity,
        customers,
        logistics,
        parcels,
        fleet,
        energy,
        planning,
        notifications,
    ):
        for router in module.routers:
            api.include_router(router)
    return api


def _operation_id(route: APIRoute) -> str:
    # Short, stable operation ids (e.g. "system_health") for the generated TypeScript client.
    return f"{route.tags[0]}_{route.name}" if route.tags else route.name


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings)
    app = FastAPI(
        debug=settings.debug,
        title="Savona Campus Robot Delivery API",
        version=__version__,
        lifespan=lifespan,
        redoc_url=None,
        generate_unique_id_function=_operation_id,
        # Every error uses {code, message, details}; document it so the generated client knows.
        responses={
            422: {"model": ErrorOut, "description": "Validation error"},
            "4XX": {"model": ErrorOut, "description": "Client error"},
            "5XX": {"model": ErrorOut, "description": "Server error"},
        },
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    install_error_handlers(app)
    app.state.stream_hub = StreamHub()
    app.include_router(build_api_router())
    return app


app = create_app()
