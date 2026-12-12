from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aegisgate.services.circuit_breaker import CircuitBreaker
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import RateLimiter

router = APIRouter()


async def _stream_with_circuit_breaker(
    stream: AsyncIterator[bytes],
    circuit_breaker: CircuitBreaker | None,
) -> AsyncIterator[bytes]:
    try:
        async for chunk in stream:
            yield chunk
    except httpx.HTTPError:
        if circuit_breaker is not None:
            circuit_breaker.record_failure()
        raise
    else:
        if circuit_breaker is not None:
            circuit_breaker.record_success()


@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "aegisgate"}


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(request: Request) -> JSONResponse | StreamingResponse:
    tenant_id = request.headers.get("X-Tenant-Id", "default").strip() or "default"
    rate_limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    rate_headers: dict[str, str] = {}

    if rate_limiter is not None:
        decision = await rate_limiter.check_limit(tenant_id)
        rate_headers = {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
        }
        if not decision.allowed:
            rate_headers["Retry-After"] = str(decision.retry_after_seconds)
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded"},
                headers=rate_headers,
            )

    raw_payload: Any = await request.json()
    if not isinstance(raw_payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    circuit_breaker: CircuitBreaker | None = getattr(
        request.app.state,
        "circuit_breaker",
        None,
    )
    if circuit_breaker is not None and not circuit_breaker.allow_request():
        return JSONResponse(
            status_code=503,
            content={"detail": "Upstream LLM service temporarily unavailable"},
            headers={
                **rate_headers,
                "Retry-After": str(circuit_breaker.retry_after_seconds()),
                "X-AegisGate-Circuit-State": circuit_breaker.state.value,
            },
        )

    payload: dict[str, Any] = raw_payload
    proxy: LLMProxyService = request.app.state.proxy_service
    request_id = str(uuid4())

    sanitized_payload, redacted_counts = await proxy.redact_payload(request_id, payload)
    headers = {
        **rate_headers,
        "X-AegisGate-Request-Id": request_id,
        "X-AegisGate-PII-Redacted": str(sum(redacted_counts.values())),
    }

    if sanitized_payload.get("stream") is True:
        stream = proxy.forward_stream(sanitized_payload, request_id=request_id)
        return StreamingResponse(
            _stream_with_circuit_breaker(stream, circuit_breaker),
            media_type="text/event-stream",
            headers=headers,
        )

    try:
        status_code, data = await proxy.forward_json(sanitized_payload, request_id=request_id)
    except (httpx.HTTPError, ValueError):
        if circuit_breaker is not None:
            circuit_breaker.record_failure()
        return JSONResponse(
            status_code=502,
            content={"detail": "Upstream LLM request failed"},
            headers=headers,
        )

    if circuit_breaker is not None:
        if status_code >= 500:
            circuit_breaker.record_failure()
        else:
            circuit_breaker.record_success()

    return JSONResponse(status_code=status_code, content=data, headers=headers)