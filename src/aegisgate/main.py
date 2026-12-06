import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis

from aegisgate.api.routes import router
from aegisgate.core.config import get_settings
from aegisgate.services.pii_detector import PIIDetector
from aegisgate.services.pii_shield import PIIShield
from aegisgate.services.pii_vault import InMemoryPIIVault, PIIVault, RedisPIIVault
from aegisgate.services.proxy import LLMProxyService

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    limits = httpx.Limits(max_keepalive_connections=50, max_connections=200)
    timeout = httpx.Timeout(settings.request_timeout_seconds)

    encryption_key = settings.pii_encryption_key.get_secret_value()
    redis_connected = False
    redis_client = Redis.from_url(settings.redis_url, socket_connect_timeout=1.0)
    vault: PIIVault

    try:
        await redis_client.ping()
        redis_connected = True
        vault = RedisPIIVault(
            redis_client=redis_client,
            encryption_key=encryption_key,
            ttl_seconds=settings.pii_vault_ttl_seconds,
        )
    except Exception:
        logger.warning("Redis unavailable; falling back to InMemoryPIIVault")
        await redis_client.aclose()
        vault = InMemoryPIIVault(encryption_key=encryption_key)

    shield = (
        PIIShield(detector=PIIDetector(), vault=vault)
        if settings.pii_redaction_enabled
        else None
    )

    try:
        async with httpx.AsyncClient(
            base_url=str(settings.upstream_base_url).rstrip("/"),
            limits=limits,
            timeout=timeout,
        ) as client:
            app.state.proxy_service = LLMProxyService(
                client=client,
                upstream_api_key=settings.upstream_api_key.get_secret_value(),
                shield=shield,
            )
            yield
    finally:
        if redis_connected:
            await redis_client.aclose()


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