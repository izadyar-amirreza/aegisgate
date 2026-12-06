from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aegisgate.services.proxy import LLMProxyService

router = APIRouter()


@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "aegisgate"}


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(request: Request) -> JSONResponse | StreamingResponse:
    raw_payload: Any = await request.json()
    if not isinstance(raw_payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    payload: dict[str, Any] = raw_payload
    proxy: LLMProxyService = request.app.state.proxy_service
    request_id = str(uuid4())

    sanitized_payload, redacted_counts = await proxy.redact_payload(request_id, payload)
    headers = {
        "X-AegisGate-Request-Id": request_id,
        "X-AegisGate-PII-Redacted": str(sum(redacted_counts.values())),
    }

    if sanitized_payload.get("stream") is True:
        return StreamingResponse(
            proxy.forward_stream(sanitized_payload, request_id=request_id),
            media_type="text/event-stream",
            headers=headers,
        )

    status_code, data = await proxy.forward_json(sanitized_payload, request_id=request_id)
    return JSONResponse(status_code=status_code, content=data, headers=headers)