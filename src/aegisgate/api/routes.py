from typing import Any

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

    if payload.get("stream") is True:
        return StreamingResponse(
            proxy.forward_stream(payload),
            media_type="text/event-stream",
        )

    status_code, data = await proxy.forward_json(payload)
    return JSONResponse(status_code=status_code, content=data)