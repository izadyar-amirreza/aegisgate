from collections.abc import AsyncIterator
from typing import Any

import httpx


class LLMProxyService:
    def __init__(self, client: httpx.AsyncClient, upstream_api_key: str) -> None:
        self._client = client
        self._upstream_api_key = upstream_api_key

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._upstream_api_key}",
            "Content-Type": "application/json",
        }

    async def forward_json(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        response = await self._client.post(
            "/chat/completions",
            json=payload,
            headers=self._build_headers(),
        )
        raw_data = response.json()
        if not isinstance(raw_data, dict):
            raise ValueError("Upstream response must be a JSON object")
        data: dict[str, Any] = raw_data
        return response.status_code, data

    async def forward_stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        async with self._client.stream(
            "POST",
            "/chat/completions",
            json=payload,
            headers=self._build_headers(),
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                yield chunk