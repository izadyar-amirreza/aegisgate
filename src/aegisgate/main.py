from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from aegisgate.api.routes import router
from aegisgate.core.config import get_settings
from aegisgate.services.proxy import LLMProxyService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    limits = httpx.Limits(max_keepalive_connections=50, max_connections=200)
    timeout = httpx.Timeout(settings.request_timeout_seconds)

    async with httpx.AsyncClient(
        base_url=str(settings.upstream_base_url).rstrip("/"),
        limits=limits,
        timeout=timeout,
    ) as client:
        app.state.proxy_service = LLMProxyService(
            client=client,
            upstream_api_key=settings.upstream_api_key.get_secret_value(),
        )
        yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(router)
    return app


app = create_app()