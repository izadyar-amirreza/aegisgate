from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from aegisgate.main import create_app
from aegisgate.services.audit_ledger import InMemoryAuditLedger, estimate_cost_usd
from aegisgate.services.proxy import LLMProxyService


def test_estimate_cost_uses_decimal_precision() -> None:
    cost = estimate_cost_usd("openai/gpt-4o-mini", prompt_tokens=1000, completion_tokens=500)
    assert cost == Decimal("0.00045000")


@pytest.mark.asyncio
async def test_audit_chain_detects_tampering() -> None:
    ledger = InMemoryAuditLedger()
    await ledger.record(
        request_id="req-1",
        tenant_id="berlin-bank",
        model="gpt-4o-mini",
        status_code=200,
        prompt_tokens=1000,
        completion_tokens=500,
        pii_redacted_count=1,
    )
    await ledger.record(
        request_id="req-2",
        tenant_id="berlin-bank",
        model="gpt-4o-mini",
        status_code=200,
        prompt_tokens=2000,
        completion_tokens=1000,
        pii_redacted_count=0,
    )

    valid_before, count_before = await ledger.verify_chain()
    assert valid_before is True
    assert count_before == 2

    ledger._records[0] = replace(ledger._records[0], cost_usd=Decimal("0.00000001"))
    valid_after, count_after = await ledger.verify_chain()
    assert valid_after is False
    assert count_after == 2


def test_finops_summary_and_audit_verify_endpoints() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-finops",
                "choices": [{"message": {"content": "Approved"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            },
        )

    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key")
        app.state.rate_limiter = None
        app.state.audit_ledger = InMemoryAuditLedger()

        res = client.post(
            "/v1/chat/completions",
            headers={"X-Tenant-Id": "munich-fin"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]},
        )
        assert res.status_code == 200
        assert res.headers["X-AegisGate-Cost-USD"] == "0.00045000"

        summary = client.get("/v1/finops/summary")
        assert summary.status_code == 200
        data = summary.json()
        assert data["total_requests"] == 1
        assert data["total_cost_usd"] == "0.00045000"
        assert data["by_tenant"]["munich-fin"]["tokens"] == 1500

        verify = client.get("/v1/audit/verify")
        assert verify.status_code == 200
        assert verify.json() == {"valid": True, "checked_records": 1}