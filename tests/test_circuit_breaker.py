import httpx
from fastapi.testclient import TestClient

from aegisgate.main import create_app
from aegisgate.services.circuit_breaker import CircuitBreaker, CircuitState
from aegisgate.services.proxy import LLMProxyService


def test_circuit_breaker_transitions_closed_open_half_open_closed() -> None:
    now = [100.0]
    breaker = CircuitBreaker(
        failure_threshold=2,
        recovery_timeout_seconds=10.0,
        clock=lambda: now[0],
    )

    def current_state() -> CircuitState:
        return breaker.state

    assert current_state() is CircuitState.CLOSED
    assert breaker.allow_request() is True

    breaker.record_failure()
    assert current_state() is CircuitState.CLOSED
    breaker.record_failure()
    assert current_state() is CircuitState.OPEN
    assert breaker.allow_request() is False
    assert breaker.retry_after_seconds() == 10

    now[0] += 10.0
    assert current_state() is CircuitState.HALF_OPEN
    assert breaker.allow_request() is True
    assert breaker.allow_request() is False

    breaker.record_failure()
    assert current_state() is CircuitState.OPEN
    assert breaker.allow_request() is False

    now[0] += 10.0
    assert breaker.allow_request() is True
    breaker.record_success()
    assert current_state() is CircuitState.CLOSED


def test_chat_completions_opens_circuit_on_upstream_500_and_recovers() -> None:
    now = [50.0]
    upstream_calls = 0
    upstream_healthy = False

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        if not upstream_healthy:
            return httpx.Response(500, json={"error": "upstream down"})
        return httpx.Response(
            200,
            json={"id": "chatcmpl-ok", "choices": [{"message": {"content": "Recovered"}}]},
        )

    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key")
        app.state.rate_limiter = None
        app.state.circuit_breaker = CircuitBreaker(
            failure_threshold=2,
            recovery_timeout_seconds=15.0,
            clock=lambda: now[0],
        )
        body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]}

        r1 = client.post("/v1/chat/completions", json=body)
        r2 = client.post("/v1/chat/completions", json=body)
        r3 = client.post("/v1/chat/completions", json=body)

        assert r1.status_code == 500
        assert r2.status_code == 500
        assert r3.status_code == 503
        assert r3.headers["X-AegisGate-Circuit-State"] == "open"
        assert int(r3.headers["Retry-After"]) >= 1
        assert upstream_calls == 2

        now[0] += 15.0
        upstream_healthy = True
        r4 = client.post("/v1/chat/completions", json=body)
        assert r4.status_code == 200
        assert r4.json()["choices"][0]["message"]["content"] == "Recovered"
        assert upstream_calls == 3