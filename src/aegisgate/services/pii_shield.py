import copy
import re
from dataclasses import dataclass
from typing import Any

from aegisgate.services.pii_detector import EntityType, PIIDetector
from aegisgate.services.pii_vault import PIIVault

_ENTITY_NAMES = "|".join(entity.value for entity in EntityType)
_PLACEHOLDER_PATTERN = re.compile(rf"\[(?:{_ENTITY_NAMES})_\d+\]")
_PARTIAL_PLACEHOLDER_PATTERN = re.compile(r"^\[[A-Z0-9_]*$")
_MAX_PLACEHOLDER_LEN = 32


@dataclass(frozen=True, slots=True)
class RedactionResult:
    redacted_text: str
    placeholder_to_original: dict[str, str]
    entity_counts: dict[str, int]


class StreamRehydrator:
    """Buffers partial placeholder prefixes split across SSE stream chunks."""

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping
        self._pending = ""

    def feed(self, text: str) -> str:
        if not self._mapping:
            return text

        combined = self._pending + text
        last_open = combined.rfind("[")
        if last_open != -1 and "]" not in combined[last_open:]:
            tail = combined[last_open:]
            if len(tail) <= _MAX_PLACEHOLDER_LEN and _PARTIAL_PLACEHOLDER_PATTERN.fullmatch(tail):
                self._pending = tail
                return PIIShield.restore_text(combined[:last_open], self._mapping)

        self._pending = ""
        return PIIShield.restore_text(combined, self._mapping)

    def flush(self) -> str:
        if not self._pending:
            return ""
        remaining = self._pending
        self._pending = ""
        return PIIShield.restore_text(remaining, self._mapping)


class PIIShield:
    def __init__(self, detector: PIIDetector, vault: PIIVault) -> None:
        self._detector = detector
        self._vault = vault

    def scrub_text(
        self,
        text: str,
        existing_value_map: dict[str, str] | None = None,
        counters: dict[str, int] | None = None,
    ) -> RedactionResult:
        matches = self._detector.detect(text)
        if not matches:
            return RedactionResult(
                redacted_text=text,
                placeholder_to_original={},
                entity_counts={},
            )

        value_to_placeholder: dict[str, str] = (
            existing_value_map if existing_value_map is not None else {}
        )
        entity_counters: dict[str, int] = counters if counters is not None else {}
        placeholder_to_original: dict[str, str] = {}
        detected_counts: dict[str, int] = {}

        parts: list[str] = []
        cursor = 0

        for match in matches:
            parts.append(text[cursor : match.start])
            placeholder = value_to_placeholder.get(match.value)
            entity_name = match.entity_type.value
            if placeholder is None:
                entity_counters[entity_name] = entity_counters.get(entity_name, 0) + 1
                placeholder = f"[{entity_name}_{entity_counters[entity_name]}]"
                value_to_placeholder[match.value] = placeholder

            placeholder_to_original[placeholder] = match.value
            detected_counts[entity_name] = detected_counts.get(entity_name, 0) + 1
            parts.append(placeholder)
            cursor = match.end

        parts.append(text[cursor:])
        return RedactionResult(
            redacted_text="".join(parts),
            placeholder_to_original=placeholder_to_original,
            entity_counts=detected_counts,
        )

    async def redact_and_store(self, request_id: str, text: str) -> RedactionResult:
        result = self.scrub_text(text)
        if result.placeholder_to_original:
            await self._vault.save_mapping(request_id, result.placeholder_to_original)
        return result

    async def redact_chat_payload(
        self,
        request_id: str,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        sanitized = copy.deepcopy(payload)
        messages = sanitized.get("messages")
        if not isinstance(messages, list):
            return sanitized, {}

        value_map: dict[str, str] = {}
        counters: dict[str, int] = {}
        all_mappings: dict[str, str] = {}
        total_counts: dict[str, int] = {}

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                res = self.scrub_text(content, existing_value_map=value_map, counters=counters)
                msg["content"] = res.redacted_text
                all_mappings.update(res.placeholder_to_original)
                for entity, count in res.entity_counts.items():
                    total_counts[entity] = total_counts.get(entity, 0) + count
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        res = self.scrub_text(
                            part["text"],
                            existing_value_map=value_map,
                            counters=counters,
                        )
                        part["text"] = res.redacted_text
                        all_mappings.update(res.placeholder_to_original)
                        for entity, count in res.entity_counts.items():
                            total_counts[entity] = total_counts.get(entity, 0) + count

        if all_mappings:
            await self._vault.save_mapping(request_id, all_mappings)
        return sanitized, total_counts

    async def rehydrate_chat_response(
        self,
        request_id: str,
        response_data: dict[str, Any],
    ) -> dict[str, Any]:
        mapping = await self._vault.get_mapping(request_id)
        if not mapping:
            return response_data

        restored = copy.deepcopy(response_data)
        choices = restored.get("choices")
        if not isinstance(choices, list):
            return restored

        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                message["content"] = self.restore_text(message["content"], mapping)
        return restored

    async def get_mapping(self, request_id: str) -> dict[str, str]:
        return await self._vault.get_mapping(request_id)

    async def rehydrate(self, request_id: str, text: str) -> str:
        mapping = await self._vault.get_mapping(request_id)
        if not mapping:
            return text
        return self.restore_text(text, mapping)

    @staticmethod
    def restore_text(text: str, mapping: dict[str, str]) -> str:
        if not mapping:
            return text
        return _PLACEHOLDER_PATTERN.sub(
            lambda match: mapping.get(match.group(0), match.group(0)),
            text,
        )