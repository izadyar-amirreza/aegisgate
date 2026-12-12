import httpx
import pytest
from fastapi.testclient import TestClient

from aegisgate.main import create_app
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import InMemoryRateLimiter


@pytest.mark.asyncio
async def test_in_memory_rate_limiter_isolates_tenants() -> None:
    limiter = InMemoryRateLimiter(limit=2, window_seconds=60)

    first = await limiter.check_limit("tenant-berlin")
    second = await limiter.check_limit("tenant-berlin")
    blocked = await limiter.check_limit("tenant-berlin")
    other_tenant = await limiter.check_limit("tenant-munich")

    assert first.allowed is True
    assert first.remaining == 1
    assert second.allowed is True
    assert second.remaining == 0
    assert blocked.allowed is False
    assert blocked.retry_after_seconds >= 1
    assert other_tenant.allowed is True
    assert other_tenant.remaining == 1


def test_chat_completions_returns_429_when_rate_limit_exceeded() -> None:
    upstream_calls = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(
            200,
            json={"id": "chatcmpl-rl", "choices": [{"message": {"content": "OK"}}]},
        )

    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key")
        app.state.rate_limiter = InMemoryRateLimiter(limit=2, window_seconds=60)
        body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]}

        r1 = client.post("/v1/chat/completions", json=body, headers={"X-Tenant-Id": "acme"})
        r2 = client.post("/v1/chat/completions", json=body, headers={"X-Tenant-Id": "acme"})
        r3 = client.post("/v1/chat/completions", json=body, headers={"X-Tenant-Id": "acme"})

        assert r1.status_code == 200
        assert r1.headers["X-RateLimit-Limit"] == "2"
        assert r1.headers["X-RateLimit-Remaining"] == "1"
        assert r2.status_code == 200
        assert r2.headers["X-RateLimit-Remaining"] == "0"
        assert r3.status_code == 429
        assert int(r3.headers["Retry-After"]) >= 1
        assert upstream_calls == 2