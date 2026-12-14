import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

from aegisgate.api.routes import router
from aegisgate.core.config import get_settings
from aegisgate.core.observability import GatewayMetrics, configure_logging
from aegisgate.services.audit_ledger import (
    AuditLedger,
    InMemoryAuditLedger,
    PostgresAuditLedger,
)
from aegisgate.services.circuit_breaker import CircuitBreaker
from aegisgate.services.pii_detector import PIIDetector
from aegisgate.services.pii_shield import PIIShield
from aegisgate.services.pii_vault import InMemoryPIIVault, PIIVault, RedisPIIVault
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import (
    InMemoryRateLimiter,
    RateLimiter,
    RedisLuaRateLimiter,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging()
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

    rate_limiter: RateLimiter | None = None
    if settings.rate_limit_enabled:
        rate_limiter = (
            RedisLuaRateLimiter(
                redis_client=redis_client,
                limit=settings.rate_limit_requests,
                window_seconds=settings.rate_limit_window_seconds,
            )
            if redis_connected
            else InMemoryRateLimiter(
                limit=settings.rate_limit_requests,
                window_seconds=settings.rate_limit_window_seconds,
            )
        )

    circuit_breaker = CircuitBreaker(
        failure_threshold=settings.circuit_breaker_failure_threshold,
        recovery_timeout_seconds=settings.circuit_breaker_recovery_seconds,
    )

    pg_pool: AsyncConnectionPool[Any] | None = None
    audit_ledger: AuditLedger | None = None
    if settings.audit_ledger_enabled:
        candidate_pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=settings.database_url,
            open=False,
            kwargs={"connect_timeout": 1},
        )
        try:
            await candidate_pool.open(wait=True, timeout=1.5)
            pg_ledger = PostgresAuditLedger(candidate_pool)
            await pg_ledger.initialize()
            pg_pool = candidate_pool
            audit_ledger = pg_ledger
        except Exception:
            logger.warning("PostgreSQL unavailable; falling back to InMemoryAuditLedger")
            await candidate_pool.close()
            audit_ledger = InMemoryAuditLedger()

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
            app.state.rate_limiter = rate_limiter
            app.state.circuit_breaker = circuit_breaker
            app.state.audit_ledger = audit_ledger
            app.state.metrics = GatewayMetrics()
            yield
    finally:
        if redis_connected:
            await redis_client.aclose()
        if pg_pool is not None:
            await pg_pool.close()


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