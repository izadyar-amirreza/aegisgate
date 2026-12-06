import json

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from aegisgate.main import create_app
from aegisgate.services.pii_detector import EntityType, PIIDetector
from aegisgate.services.pii_shield import PIIShield, StreamRehydrator
from aegisgate.services.pii_vault import InMemoryPIIVault
from aegisgate.services.proxy import LLMProxyService

VALID_IBAN = "DE89 3704 0044 0532 0130 00"
INVALID_IBAN = "DE89 3704 0044 0532 0130 01"
VALID_STEUER_ID = "86095742719"
FAKE_ORDER_ID = "12345678901"
VALID_CARD = "4532-0151-1283-0366"
INVALID_CARD = "4532-0151-1283-0367"


def test_detector_validates_german_and_eu_pii() -> None:
    detector = PIIDetector()
    text = (
        f"IBAN: {VALID_IBAN}, BadIBAN: {INVALID_IBAN}, "
        f"Steuer: {VALID_STEUER_ID}, Order: {FAKE_ORDER_ID}, "
        f"Card: {VALID_CARD}, BadCard: {INVALID_CARD}, "
        f"Phone: +49 30 1234 5678, Mail: max@firma.de"
    )
    matches = detector.detect(text)
    found_types = [m.entity_type for m in matches]
    found_values = [m.value for m in matches]

    assert found_types == [
        EntityType.IBAN,
        EntityType.DE_STEUER_ID,
        EntityType.CREDIT_CARD,
        EntityType.PHONE,
        EntityType.EMAIL,
    ]
    assert INVALID_IBAN not in found_values
    assert FAKE_ORDER_ID not in found_values
    assert INVALID_CARD not in found_values


@pytest.mark.asyncio
async def test_vault_encrypts_data_and_rejects_wrong_key() -> None:
    key_1 = Fernet.generate_key().decode("ascii")
    key_2 = Fernet.generate_key().decode("ascii")
    vault = InMemoryPIIVault(encryption_key=key_1)

    await vault.save_mapping("req-1", {"[IBAN_1]": VALID_IBAN})
    raw_stored = vault._store["req-1"]
    assert VALID_IBAN.encode("utf-8") not in raw_stored

    restored = await vault.get_mapping("req-1")
    assert restored == {"[IBAN_1]": VALID_IBAN}

    wrong_vault = InMemoryPIIVault(encryption_key=key_2)
    wrong_vault._store["req-1"] = raw_stored
    with pytest.raises(ValueError, match="Failed to decrypt"):
        await wrong_vault.get_mapping("req-1")


def test_stream_rehydrator_handles_split_placeholders() -> None:
    rehydrator = StreamRehydrator({"[IBAN_1]": VALID_IBAN})
    out_1 = rehydrator.feed("Send to [IB")
    out_2 = rehydrator.feed("AN_")
    out_3 = rehydrator.feed("1] now")
    tail = rehydrator.flush()

    assert out_1 == "Send to "
    assert out_2 == ""
    assert out_3 == f"{VALID_IBAN} now"
    assert tail == ""

    normal = StreamRehydrator({"[IBAN_1]": VALID_IBAN})
    assert normal.feed("Status [open") == "Status [open"
    assert normal.flush() == ""

    upper = StreamRehydrator({"[IBAN_1]": VALID_IBAN})
    assert upper.feed("Status [OK") == "Status "
    assert upper.flush() == "[OK"


def test_proxy_json_redacts_upstream_and_rehydrates_client() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        user_msg = sent["messages"][0]["content"]
        assert VALID_IBAN not in user_msg
        assert VALID_STEUER_ID not in user_msg
        assert "[IBAN_1]" in user_msg
        assert "[DE_STEUER_ID_1]" in user_msg

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-pii",
                "choices": [
                    {"message": {"content": "Confirmed [IBAN_1] and [DE_STEUER_ID_1]."}}
                ],
            },
        )

    vault = InMemoryPIIVault(Fernet.generate_key().decode("ascii"))
    shield = PIIShield(detector=PIIDetector(), vault=vault)
    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key", shield=shield)
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "user",
                        "content": f"Check IBAN {VALID_IBAN} and Steuer {VALID_STEUER_ID}",
                    }
                ],
            },
        )
        assert response.status_code == 200
        assert response.headers["X-AegisGate-PII-Redacted"] == "2"
        assert "X-AegisGate-Request-Id" in response.headers
        content = response.json()["choices"][0]["message"]["content"]
        assert content == f"Confirmed {VALID_IBAN} and {VALID_STEUER_ID}."


def test_proxy_stream_redacts_and_rehydrates_split_chunks() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        assert VALID_IBAN not in sent["messages"][0]["content"]
        assert "[IBAN_1]" in sent["messages"][0]["content"]

        sse_body = (
            b'data: {"choices":[{"delta":{"content":"Account [IB"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"AN_1] verified"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            content=sse_body,
            headers={"Content-Type": "text/event-stream"},
        )

    vault = InMemoryPIIVault(Fernet.generate_key().decode("ascii"))
    shield = PIIShield(detector=PIIDetector(), vault=vault)
    mock_client = httpx.AsyncClient(
        base_url="https://mock.upstream/v1",
        transport=httpx.MockTransport(mock_handler),
    )

    app = create_app()
    with TestClient(app) as client:
        app.state.proxy_service = LLMProxyService(mock_client, "dummy-key", shield=shield)
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": f"Verify {VALID_IBAN}"}],
            },
        )
        assert response.status_code == 200
        assert response.headers["X-AegisGate-PII-Redacted"] == "1"
        assert VALID_IBAN in response.text
        assert "[IBAN_1]" not in response.text