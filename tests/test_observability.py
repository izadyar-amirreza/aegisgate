import json
import logging

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from aegisgate.core.observability import JsonLogFormatter
from aegisgate.main import create_app
from aegisgate.services.audit_ledger import InMemoryAuditLedger
from aegisgate.services.pii_detector import PIIDetector
from aegisgate.services.pii_shield import PIIShield
from aegisgate.services.pii_vault import InMemoryPIIVault
from aegisgate.services.proxy import LLMProxyService
from aegisgate.services.rate_limiter import InMemoryRateLimiter


def test_json_log_formatter_emits_structured_metadata() -> None:
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="aegisgate.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="chat_completion_processed",
        args=(),
        exc_info=None,
    )
    record.fields = {"request_id": "req-42", "tenant_id": "berlin", "status_code": 200}

    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "chat_completion_processed"
    assert parsed["request_id"] == "req-42"
    assert parsed["tenant_id"] == "berlin"
    assert "timestamp" in parsed


def test_metrics_endpoint_tracks_requests_pii_and_rate_limits() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"id": "chatcmpl-obs", "choices": [{"message": {"content": "OK"}}]},
        )

    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )
    shield = PIIShield(
        detector=PIIDetector(),
        vault=InMemoryPIIVault(Fernet.generate_key().decode()),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key", shield=shield)
        app.state.rate_limiter = InMemoryRateLimiter(limit=1, window_seconds=60)
        app.state.audit_ledger = InMemoryAuditLedger()

        body = {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "IBAN DE89 3704 0044 0532 0130 00"}],
        }
        r1 = client.post("/v1/chat/completions", json=body, headers={"X-Tenant-Id": "bank-de"})
        r2 = client.post("/v1/chat/completions", json=body, headers={"X-Tenant-Id": "bank-de"})
        assert r1.status_code == 200
        assert r2.status_code == 429

        metrics_res = client.get("/metrics")
        assert metrics_res.status_code == 200
        assert "text/plain" in metrics_res.headers["content-type"]
        text = metrics_res.text
        expected_metric = (
            'aegisgate_requests_total{'
            'model="gpt-4o-mini",status_code="200",tenant_id="bank-de"'
            '} 1.0'
        )
        assert expected_metric in text
        assert 'aegisgate_pii_redacted_total{entity_type="IBAN"} 1.0' in text
        assert 'aegisgate_rate_limited_total{tenant_id="bank-de"} 1.0' in text
        assert "aegisgate_request_duration_seconds_count" in text