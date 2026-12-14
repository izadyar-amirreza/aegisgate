import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from aegisgate.core.observability import GatewayMetrics
from aegisgate.services.audit_ledger import AuditLedger
from aegisgate.services.circuit_breaker import CircuitBreaker
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import RateLimiter

router = APIRouter()
access_logger = logging.getLogger("aegisgate.access")


def _safe_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _log_gateway_event(
    *,
    request_id: str,
    tenant_id: str,
    model: str,
    status_code: int,
    duration_seconds: float,
    pii_redacted: int,
    stream: bool,
    cost_usd: str | None = None,
) -> None:
    fields: dict[str, Any] = {
        "request_id": request_id,
        "tenant_id": tenant_id,
        "model": model,
        "status_code": status_code,
        "latency_ms": round(duration_seconds * 1000, 2),
        "pii_redacted": pii_redacted,
        "stream": stream,
    }
    if cost_usd is not None:
        fields["cost_usd"] = cost_usd
    access_logger.info("chat_completion_processed", extra={"fields": fields})


async def _stream_with_hooks(
    stream: AsyncIterator[bytes],
    *,
    circuit_breaker: CircuitBreaker | None,
    audit_ledger: AuditLedger | None,
    metrics: GatewayMetrics | None,
    started_at: float,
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
        duration = time.perf_counter() - started_at
        if metrics is not None:
            metrics.record_request(
                tenant_id=tenant_id,
                model=model,
                status_code=status_code,
                duration_seconds=duration,
                stream=True,
            )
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
        _log_gateway_event(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            status_code=status_code,
            duration_seconds=duration,
            pii_redacted=pii_redacted_count,
            stream=True,
        )


@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "aegisgate"}


@router.get("/metrics")
async def prometheus_metrics(request: Request) -> Response:
    metrics: GatewayMetrics | None = getattr(request.app.state, "metrics", None)
    if metrics is None:
        raise HTTPException(status_code=503, detail="Metrics are disabled")
    payload, content_type = metrics.render_prometheus()
    return Response(content=payload, media_type=content_type)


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
    started_at = time.perf_counter()
    request_id = str(uuid4())
    tenant_id = request.headers.get("X-Tenant-Id", "default").strip() or "default"
    rate_limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    metrics: GatewayMetrics | None = getattr(request.app.state, "metrics", None)
    rate_headers: dict[str, str] = {}

    if rate_limiter is not None:
        decision = await rate_limiter.check_limit(tenant_id)
        rate_headers = {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
        }
        if not decision.allowed:
            rate_headers["Retry-After"] = str(decision.retry_after_seconds)
            duration = time.perf_counter() - started_at
            if metrics is not None:
                metrics.record_rate_limited(tenant_id)
                metrics.record_request(
                    tenant_id=tenant_id,
                    model="unknown",
                    status_code=429,
                    duration_seconds=duration,
                    stream=False,
                )
            _log_gateway_event(
                request_id=request_id,
                tenant_id=tenant_id,
                model="unknown",
                status_code=429,
                duration_seconds=duration,
                pii_redacted=0,
                stream=False,
            )
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded"},
                headers=rate_headers,
            )

    raw_payload: Any = await request.json()
    if not isinstance(raw_payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    model = str(raw_payload.get("model", "unknown"))
    circuit_breaker: CircuitBreaker | None = getattr(
        request.app.state,
        "circuit_breaker",
        None,
    )
    if circuit_breaker is not None and not circuit_breaker.allow_request():
        duration = time.perf_counter() - started_at
        if metrics is not None:
            metrics.record_circuit_rejection()
            metrics.record_request(
                tenant_id=tenant_id,
                model=model,
                status_code=503,
                duration_seconds=duration,
                stream=False,
            )
        _log_gateway_event(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            status_code=503,
            duration_seconds=duration,
            pii_redacted=0,
            stream=False,
        )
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

    sanitized_payload, redacted_counts = await proxy.redact_payload(request_id, payload)
    pii_redacted_count = sum(redacted_counts.values())
    if metrics is not None:
        metrics.record_pii_redacted(redacted_counts)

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
                metrics=metrics,
                started_at=started_at,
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
        duration = time.perf_counter() - started_at
        if circuit_breaker is not None:
            circuit_breaker.record_failure()
        if metrics is not None:
            metrics.record_request(
                tenant_id=tenant_id,
                model=model,
                status_code=502,
                duration_seconds=duration,
                stream=False,
            )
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
        _log_gateway_event(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            status_code=502,
            duration_seconds=duration,
            pii_redacted=pii_redacted_count,
            stream=False,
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

    cost_usd_str: str | None = None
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
        cost_usd_str = f"{entry.cost_usd:.8f}"
        headers["X-AegisGate-Cost-USD"] = cost_usd_str

    duration = time.perf_counter() - started_at
    if metrics is not None:
        metrics.record_request(
            tenant_id=tenant_id,
            model=model,
            status_code=status_code,
            duration_seconds=duration,
            stream=False,
        )
    _log_gateway_event(
        request_id=request_id,
        tenant_id=tenant_id,
        model=model,
        status_code=status_code,
        duration_seconds=duration,
        pii_redacted=pii_redacted_count,
        stream=False,
        cost_usd=cost_usd_str,
    )

    return JSONResponse(status_code=status_code, content=data, headers=headers)