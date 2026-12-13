import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from psycopg_pool import AsyncConnectionPool

GENESIS_HASH = "GENESIS"
_AUDIT_CHAIN_LOCK_ID = 73910421

_MODEL_PRICING_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "claude-3.5-sonnet": (Decimal("3.00"), Decimal("15.00")),
    "claude-3-5-sonnet": (Decimal("3.00"), Decimal("15.00")),
}
_DEFAULT_PRICING_PER_1M: tuple[Decimal, Decimal] = (
    Decimal("1.00"),
    Decimal("3.00"),
)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS audit_ledger (
    id BIGSERIAL PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL,
    model TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_usd NUMERIC(18, 8) NOT NULL,
    pii_redacted_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL
);
"""


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> Decimal:
    normalized = model.lower().split("/")[-1]
    in_rate, out_rate = _DEFAULT_PRICING_PER_1M
    for prefix, rates in _MODEL_PRICING_PER_1M.items():
        if normalized.startswith(prefix):
            in_rate, out_rate = rates
            break

    million = Decimal("1000000")
    cost = (
        Decimal(max(0, prompt_tokens)) * in_rate
        + Decimal(max(0, completion_tokens)) * out_rate
    ) / million
    return cost.quantize(Decimal("0.00000001"))


def compute_record_hash(
    *,
    request_id: str,
    tenant_id: str,
    model: str,
    status_code: int,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: Decimal,
    pii_redacted_count: int,
    created_at: str,
    prev_hash: str,
) -> str:
    canonical = json.dumps(
        {
            "request_id": request_id,
            "tenant_id": tenant_id,
            "model": model,
            "status_code": status_code,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": f"{cost_usd:.8f}",
            "pii_redacted_count": pii_redacted_count,
            "created_at": created_at,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AuditRecord:
    request_id: str
    tenant_id: str
    model: str
    status_code: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    pii_redacted_count: int
    created_at: str
    prev_hash: str
    record_hash: str


class AuditLedger(Protocol):
    async def record(
        self,
        *,
        request_id: str,
        tenant_id: str,
        model: str,
        status_code: int,
        prompt_tokens: int,
        completion_tokens: int,
        pii_redacted_count: int,
    ) -> AuditRecord: ...

    async def get_summary(self) -> dict[str, Any]: ...

    async def verify_chain(self) -> tuple[bool, int]: ...


def _verify_records(records: list[AuditRecord]) -> tuple[bool, int]:
    expected_prev = GENESIS_HASH
    for item in records:
        if item.prev_hash != expected_prev:
            return False, len(records)
        expected_hash = compute_record_hash(
            request_id=item.request_id,
            tenant_id=item.tenant_id,
            model=item.model,
            status_code=item.status_code,
            prompt_tokens=item.prompt_tokens,
            completion_tokens=item.completion_tokens,
            cost_usd=item.cost_usd,
            pii_redacted_count=item.pii_redacted_count,
            created_at=item.created_at,
            prev_hash=item.prev_hash,
        )
        if item.record_hash != expected_hash:
            return False, len(records)
        expected_prev = item.record_hash
    return True, len(records)


class InMemoryAuditLedger:
    def __init__(self) -> None:
        self._records: list[AuditRecord] = []
        self._lock = asyncio.Lock()

    async def record(
        self,
        *,
        request_id: str,
        tenant_id: str,
        model: str,
        status_code: int,
        prompt_tokens: int,
        completion_tokens: int,
        pii_redacted_count: int,
    ) -> AuditRecord:
        async with self._lock:
            prev_hash = self._records[-1].record_hash if self._records else GENESIS_HASH
            created_at = datetime.now(UTC).isoformat()
            cost_usd = estimate_cost_usd(model, prompt_tokens, completion_tokens)
            record_hash = compute_record_hash(
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                status_code=status_code,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                pii_redacted_count=pii_redacted_count,
                created_at=created_at,
                prev_hash=prev_hash,
            )
            entry = AuditRecord(
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                status_code=status_code,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                pii_redacted_count=pii_redacted_count,
                created_at=created_at,
                prev_hash=prev_hash,
                record_hash=record_hash,
            )
            self._records.append(entry)
            return entry

    async def get_summary(self) -> dict[str, Any]:
        total_cost = Decimal("0")
        total_prompt = 0
        total_completion = 0
        total_pii = 0
        tenants: dict[str, dict[str, Any]] = {}

        for item in self._records:
            total_cost += item.cost_usd
            total_prompt += item.prompt_tokens
            total_completion += item.completion_tokens
            total_pii += item.pii_redacted_count

            t_stats = tenants.setdefault(
                item.tenant_id,
                {"requests": 0, "tokens": 0, "cost_usd": Decimal("0"), "pii_redacted": 0},
            )
            t_stats["requests"] += 1
            t_stats["tokens"] += item.prompt_tokens + item.completion_tokens
            t_stats["cost_usd"] += item.cost_usd
            t_stats["pii_redacted"] += item.pii_redacted_count

        formatted_tenants = {
            tid: {
                "requests": stats["requests"],
                "tokens": stats["tokens"],
                "cost_usd": f"{stats['cost_usd']:.8f}",
                "pii_redacted": stats["pii_redacted"],
            }
            for tid, stats in tenants.items()
        }
        return {
            "total_requests": len(self._records),
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_cost_usd": f"{total_cost:.8f}",
            "total_pii_redacted": total_pii,
            "by_tenant": formatted_tenants,
        }

    async def verify_chain(self) -> tuple[bool, int]:
        return _verify_records(self._records)


class PostgresAuditLedger:
    def __init__(self, pool: AsyncConnectionPool[Any]) -> None:
        self._pool = pool

    async def initialize(self) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(_CREATE_TABLE_SQL)
            await conn.commit()

    async def record(
        self,
        *,
        request_id: str,
        tenant_id: str,
        model: str,
        status_code: int,
        prompt_tokens: int,
        completion_tokens: int,
        pii_redacted_count: int,
    ) -> AuditRecord:
        created_at = datetime.now(UTC).isoformat()
        cost_usd = estimate_cost_usd(model, prompt_tokens, completion_tokens)

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_AUDIT_CHAIN_LOCK_ID,))
            await cur.execute("SELECT record_hash FROM audit_ledger ORDER BY id DESC LIMIT 1")
            row = await cur.fetchone()
            prev_hash = str(row[0]) if row is not None else GENESIS_HASH
            record_hash = compute_record_hash(
                request_id=request_id,
                tenant_id=tenant_id,
                model=model,
                status_code=status_code,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                pii_redacted_count=pii_redacted_count,
                created_at=created_at,
                prev_hash=prev_hash,
            )
            await cur.execute(
                """
                INSERT INTO audit_ledger (
                    request_id, tenant_id, model, status_code,
                    prompt_tokens, completion_tokens, cost_usd,
                    pii_redacted_count, created_at, prev_hash, record_hash
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    request_id,
                    tenant_id,
                    model,
                    status_code,
                    prompt_tokens,
                    completion_tokens,
                    cost_usd,
                    pii_redacted_count,
                    created_at,
                    prev_hash,
                    record_hash,
                ),
            )

        return AuditRecord(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            status_code=status_code,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            pii_redacted_count=pii_redacted_count,
            created_at=created_at,
            prev_hash=prev_hash,
            record_hash=record_hash,
        )

    async def get_summary(self) -> dict[str, Any]:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(prompt_tokens), 0),
                    COALESCE(SUM(completion_tokens), 0),
                    COALESCE(SUM(cost_usd), 0),
                    COALESCE(SUM(pii_redacted_count), 0)
                FROM audit_ledger
                """
            )
            totals = await cur.fetchone()
            await cur.execute(
                """
                SELECT
                    tenant_id,
                    COUNT(*),
                    COALESCE(SUM(prompt_tokens + completion_tokens), 0),
                    COALESCE(SUM(cost_usd), 0),
                    COALESCE(SUM(pii_redacted_count), 0)
                FROM audit_ledger
                GROUP BY tenant_id
                """
            )
            tenant_rows = await cur.fetchall()

        total_requests = int(totals[0]) if totals else 0
        total_prompt = int(totals[1]) if totals else 0
        total_completion = int(totals[2]) if totals else 0
        total_cost = Decimal(str(totals[3])) if totals else Decimal("0")
        total_pii = int(totals[4]) if totals else 0

        by_tenant = {
            str(r[0]): {
                "requests": int(r[1]),
                "tokens": int(r[2]),
                "cost_usd": f"{Decimal(str(r[3])):.8f}",
                "pii_redacted": int(r[4]),
            }
            for r in tenant_rows
        }
        return {
            "total_requests": total_requests,
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_cost_usd": f"{total_cost:.8f}",
            "total_pii_redacted": total_pii,
            "by_tenant": by_tenant,
        }

    async def verify_chain(self) -> tuple[bool, int]:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT
                    request_id, tenant_id, model, status_code,
                    prompt_tokens, completion_tokens, cost_usd,
                    pii_redacted_count, created_at, prev_hash, record_hash
                FROM audit_ledger
                ORDER BY id ASC
                """
            )
            rows = await cur.fetchall()

        records = [
            AuditRecord(
                request_id=str(r[0]),
                tenant_id=str(r[1]),
                model=str(r[2]),
                status_code=int(r[3]),
                prompt_tokens=int(r[4]),
                completion_tokens=int(r[5]),
                cost_usd=Decimal(str(r[6])),
                pii_redacted_count=int(r[7]),
                created_at=str(r[8]),
                prev_hash=str(r[9]),
                record_hash=str(r[10]),
            )
            for r in rows
        ]
        return _verify_records(records)