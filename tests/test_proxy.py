import httpx
from fastapi.testclient import TestClient

from aegisgate.main import create_app
from aegisgate.services.proxy import LLMProxyService


def test_proxy_forwards_json_request() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer dummy-key"
        return httpx.Response(
            200,
            json={"id": "chatcmpl-test", "choices": [{"message": {"content": "Hallo!"}}]},
        )

    transport = httpx.MockTransport(mock_handler)
    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=transport,
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key")
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "Hallo!"


def test_proxy_forwards_stream_request() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        chunks = b'data: {"delta":"Hal"}\n\ndata: {"delta":"lo!"}\n\ndata: [DONE]\n\n'
        return httpx.Response(
            200,
            content=chunks,
            headers={"Content-Type": "text/event-stream"},
        )

    transport = httpx.MockTransport(mock_handler)
    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=transport,
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key")
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        assert 'data: {"delta":"Hal"}' in response.text
        assert "data: [DONE]" in response.text


def test_chat_completions_rejects_non_object_json() -> None:
    app = create_app()
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=["not", "an", "object"])
        assert response.status_code == 400
        assert response.json()["detail"] == "Request body must be a JSON object"