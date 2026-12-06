import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from aegisgate.services.pii_shield import PIIShield, StreamRehydrator


class LLMProxyService:
    def __init__(
        self,
        client: httpx.AsyncClient,
        upstream_api_key: str,
        shield: PIIShield | None = None,
    ) -> None:
        self._client = client
        self._upstream_api_key = upstream_api_key
        self._shield = shield

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._upstream_api_key}",
            "Content-Type": "application/json",
        }

    async def redact_payload(
        self,
        request_id: str,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        if self._shield is None:
            return payload, {}
        return await self._shield.redact_chat_payload(request_id, payload)

    async def forward_json(
        self,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        response = await self._client.post(
            "/chat/completions",
            json=payload,
            headers=self._build_headers(),
        )
        raw_data = response.json()
        if not isinstance(raw_data, dict):
            raise ValueError("Upstream response must be a JSON object")
        data: dict[str, Any] = raw_data

        if self._shield is not None and request_id is not None and response.status_code == 200:
            data = await self._shield.rehydrate_chat_response(request_id, data)

        return response.status_code, data

    async def forward_stream(
        self,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> AsyncIterator[bytes]:
        mapping: dict[str, str] = {}
        if self._shield is not None and request_id is not None:
            mapping = await self._shield.get_mapping(request_id)

        async with self._client.stream(
            "POST",
            "/chat/completions",
            json=payload,
            headers=self._build_headers(),
        ) as response:
            response.raise_for_status()
            if not mapping:
                async for chunk in response.aiter_bytes():
                    yield chunk
                return

            rehydrator = StreamRehydrator(mapping)
            line_buffer = ""
            async for chunk in response.aiter_bytes():
                line_buffer += chunk.decode("utf-8", errors="replace")
                while "\n" in line_buffer:
                    line, line_buffer = line_buffer.split("\n", 1)
                    processed = self._process_sse_line(line, rehydrator)
                    yield (processed + "\n").encode("utf-8")

            if line_buffer:
                processed = self._process_sse_line(line_buffer, rehydrator)
                yield processed.encode("utf-8")

    @staticmethod
    def _process_sse_line(line: str, rehydrator: StreamRehydrator) -> str:
        clean = line.rstrip("\r")
        if not clean.startswith("data:"):
            return line

        data_str = clean[5:].strip()
        if data_str == "[DONE]":
            leftover = rehydrator.flush()
            if leftover:
                flush_payload = json.dumps(
                    {"choices": [{"delta": {"content": leftover}}]},
                    ensure_ascii=False,
                )
                return f"data: {flush_payload}\n\n{line}"
            return line

        try:
            event = json.loads(data_str)
        except json.JSONDecodeError:
            return line

        if not isinstance(event, dict):
            return line

        choices = event.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    delta["content"] = rehydrator.feed(delta["content"])
            return f"data: {json.dumps(event, ensure_ascii=False)}"

        return line