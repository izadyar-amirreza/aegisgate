import re
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum


class EntityType(StrEnum):
    IBAN = "IBAN"
    DE_STEUER_ID = "DE_STEUER_ID"
    CREDIT_CARD = "CREDIT_CARD"
    EMAIL = "EMAIL"
    PHONE = "PHONE"


@dataclass(frozen=True, slots=True)
class PIIMatch:
    entity_type: EntityType
    start: int
    end: int
    value: str


_IBAN_PATTERN = re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]){11,30}\b")
_EMAIL_PATTERN = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\+49|0049)[\s./-]?(?:\(0\))?[\s./-]?\d{2,5}(?:[\s./-]?\d{2,5}){1,3}\b"
)
_CREDIT_CARD_PATTERN = re.compile(r"(?<![A-Z]{2}\d{2}[\s-])\b[2-6](?:[\s-]?\d){12,18}\b")
_STEUER_ID_PATTERN = re.compile(r"\b[1-9](?:[\s-]?\d){10}\b")


def is_valid_iban(raw: str) -> bool:
    cleaned = re.sub(r"[\s-]+", "", raw).upper()
    if not cleaned.isalnum() or not (15 <= len(cleaned) <= 34):
        return False
    if not (cleaned[:2].isalpha() and cleaned[2:4].isdigit()):
        return False
    if cleaned.startswith("DE") and len(cleaned) != 22:
        return False

    rearranged = cleaned[4:] + cleaned[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


def is_valid_german_steuer_id(raw: str) -> bool:
    digits = re.sub(r"[\s-]+", "", raw)
    if len(digits) != 11 or not digits.isdigit() or digits[0] == "0":
        return False

    counts = sorted(Counter(digits[:10]).values())
    if counts not in ([1, 1, 1, 1, 1, 1, 1, 1, 2], [1, 1, 1, 1, 1, 1, 1, 3]):
        return False
    if re.search(r"(\d)\1\1", digits[:10]):
        return False

    product = 10
    for ch in digits[:10]:
        total = (int(ch) + product) % 10 or 10
        product = (total * 2) % 11

    check_digit = 0 if product == 1 else 11 - product
    return check_digit == int(digits[10])


def is_valid_luhn(raw: str) -> bool:
    digits = re.sub(r"[\s-]+", "", raw)
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False

    checksum = 0
    for idx, ch in enumerate(reversed(digits)):
        num = int(ch)
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        checksum += num
    return checksum % 10 == 0


class PIIDetector:
    _PATTERNS: tuple[tuple[EntityType, re.Pattern[str]], ...] = (
        (EntityType.IBAN, _IBAN_PATTERN),
        (EntityType.EMAIL, _EMAIL_PATTERN),
        (EntityType.PHONE, _PHONE_PATTERN),
        (EntityType.CREDIT_CARD, _CREDIT_CARD_PATTERN),
        (EntityType.DE_STEUER_ID, _STEUER_ID_PATTERN),
    )

    def detect(self, text: str) -> list[PIIMatch]:
        candidates: list[PIIMatch] = []

        for entity_type, pattern in self._PATTERNS:
            for match in pattern.finditer(text):
                value = match.group(0)
                if not self._validate(entity_type, value):
                    continue
                candidates.append(
                    PIIMatch(
                        entity_type=entity_type,
                        start=match.start(),
                        end=match.end(),
                        value=value,
                    )
                )

        candidates.sort(key=lambda item: (item.start, -(item.end - item.start)))
        resolved: list[PIIMatch] = []
        last_end = -1
        for item in candidates:
            if item.start >= last_end:
                resolved.append(item)
                last_end = item.end
        return resolved

    def _validate(self, entity_type: EntityType, value: str) -> bool:
        if entity_type is EntityType.IBAN:
            return is_valid_iban(value)
        if entity_type is EntityType.DE_STEUER_ID:
            return is_valid_german_steuer_id(value)
        if entity_type is EntityType.CREDIT_CARD:
            return is_valid_luhn(value)
        return True