import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    logger = logging.getLogger("aegisgate")
    logger.setLevel(level.upper())
    has_json_handler = any(
        isinstance(handler.formatter, JsonLogFormatter) for handler in logger.handlers
    )
    if not has_json_handler:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        logger.addHandler(handler)
    logger.propagate = False


class GatewayMetrics:
    def __init__(self) -> None:
        self._registry = CollectorRegistry()
        self._requests_total = Counter(
            "aegisgate_requests_total",
            "Total gateway chat completion requests",
            ["tenant_id", "model", "status_code"],
            registry=self._registry,
        )
        self._request_duration_seconds = Histogram(
            "aegisgate_request_duration_seconds",
            "Gateway request latency in seconds",
            ["model", "stream"],
            registry=self._registry,
        )
        self._pii_redacted_total = Counter(
            "aegisgate_pii_redacted_total",
            "Total PII entities redacted prior to upstream dispatch",
            ["entity_type"],
            registry=self._registry,
        )
        self._rate_limited_total = Counter(
            "aegisgate_rate_limited_total",
            "Total requests rejected by tenant rate limiter",
            ["tenant_id"],
            registry=self._registry,
        )
        self._circuit_open_rejections_total = Counter(
            "aegisgate_circuit_open_rejections_total",
            "Total requests rejected while upstream circuit breaker is open",
            registry=self._registry,
        )

    def record_request(
        self,
        *,
        tenant_id: str,
        model: str,
        status_code: int,
        duration_seconds: float,
        stream: bool,
    ) -> None:
        self._requests_total.labels(
            tenant_id=tenant_id,
            model=model,
            status_code=str(status_code),
        ).inc()
        self._request_duration_seconds.labels(
            model=model,
            stream="true" if stream else "false",
        ).observe(max(0.0, duration_seconds))

    def record_pii_redacted(self, counts: Mapping[Any, int]) -> None:
        for entity_type, count in counts.items():
            if count > 0:
                self._pii_redacted_total.labels(entity_type=str(entity_type)).inc(count)

    def record_rate_limited(self, tenant_id: str) -> None:
        self._rate_limited_total.labels(tenant_id=tenant_id).inc()

    def record_circuit_rejection(self) -> None:
        self._circuit_open_rejections_total.inc()

    def render_prometheus(self) -> tuple[bytes, str]:
        return generate_latest(self._registry), CONTENT_TYPE_LATEST