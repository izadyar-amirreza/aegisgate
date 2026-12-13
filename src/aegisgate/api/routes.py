from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aegisgate.services.audit_ledger import AuditLedger
from aegisgate.services.circuit_breaker import CircuitBreaker
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import RateLimiter

router = APIRouter()


def _safe_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


async def _stream_with_hooks(
    stream: AsyncIterator[bytes],
    *,
    circuit_breaker: CircuitBreaker | None,
    audit_ledger: AuditLedger | None,
    request_id: str,
    tenant_id: str,
    model: str,
    pii_redacted_count: int,
) -> AsyncIterator[bytes]:
    status_code = 200
    try:
        async for chunk in stream:
            yield chunk
    except httpx.HTTPError:
        status_code = 502
        if circuit_breaker is not None:
            circuit_breaker.record_failure()
        raise
    else:
        if circuit_breaker is not None:
            circuit_breaker.record_success()
    finally:
        if audit_ledger is not None:
            await audit_ledger.record(
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                status_code=status_code,
                prompt_tokens=0,
                completion_tokens=0,
                pii_redacted_count=pii_redacted_count,
            )


@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "aegisgate"}


@router.get("/v1/finops/summary")
async def finops_summary(request: Request) -> dict[str, Any]:
    ledger: AuditLedger | None = getattr(request.app.state, "audit_ledger", None)
    if ledger is None:
        raise HTTPException(status_code=503, detail="Audit ledger is disabled")
    return await ledger.get_summary()


@router.get("/v1/audit/verify")
async def audit_verify(request: Request) -> dict[str, Any]:
    ledger: AuditLedger | None = getattr(request.app.state, "audit_ledger", None)
    if ledger is None:
        raise HTTPException(status_code=503, detail="Audit ledger is disabled")
    valid, checked = await ledger.verify_chain()
    return {"valid": valid, "checked_records": checked}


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
    audit_ledger: AuditLedger | None = getattr(request.app.state, "audit_ledger", None)
    request_id = str(uuid4())
    model = str(payload.get("model", "unknown"))

    sanitized_payload, redacted_counts = await proxy.redact_payload(request_id, payload)
    pii_redacted_count = sum(redacted_counts.values())
    headers = {
        **rate_headers,
        "X-AegisGate-Request-Id": request_id,
        "X-AegisGate-PII-Redacted": str(pii_redacted_count),
    }

    if sanitized_payload.get("stream") is True:
        stream = proxy.forward_stream(sanitized_payload, request_id=request_id)
        return StreamingResponse(
            _stream_with_hooks(
                stream,
                circuit_breaker=circuit_breaker,
                audit_ledger=audit_ledger,
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                pii_redacted_count=pii_redacted_count,
            ),
            media_type="text/event-stream",
            headers=headers,
        )

    try:
        status_code, data = await proxy.forward_json(sanitized_payload, request_id=request_id)
    except (httpx.HTTPError, ValueError):
        if circuit_breaker is not None:
            circuit_breaker.record_failure()
        if audit_ledger is not None:
            await audit_ledger.record(
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                status_code=502,
                prompt_tokens=0,
                completion_tokens=0,
                pii_redacted_count=pii_redacted_count,
            )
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

    if audit_ledger is not None:
        usage = data.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        entry = await audit_ledger.record(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            status_code=status_code,
            prompt_tokens=_safe_int(usage_dict.get("prompt_tokens")),
            completion_tokens=_safe_int(usage_dict.get("completion_tokens")),
            pii_redacted_count=pii_redacted_count,
        )
        headers["X-AegisGate-Cost-USD"] = f"{entry.cost_usd:.8f}"

    return JSONResponse(status_code=status_code, content=data, headers=headers)