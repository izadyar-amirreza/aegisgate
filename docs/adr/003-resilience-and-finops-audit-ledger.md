# ADR 003: Distributed Rate Limiting, Circuit Breaker, and Tamper-Evident FinOps Ledger

## Status
Accepted

## Context
Enterprise LLM gateways serving multiple internal teams or external tenants must prevent runaway API spend, isolate upstream provider outages, and maintain auditable usage records aligned with European governance standards (such as German GoBD immutability principles).

## Decision
- **Atomic Multi-Tenant Rate Limiting:** Execute a sliding-window algorithm inside Redis via a single Lua script (`ZREMRANGEBYSCORE`, `ZCARD`, `ZADD`, `PEXPIRE`) to eliminate cross-instance race conditions and minimize network round-trips.
- **Upstream Circuit Breaker:** Implement a `CLOSED -> OPEN -> HALF_OPEN` state machine that trips only on upstream `5xx` responses or network failures, preventing client `4xx` errors from causing self-inflicted outages.
- **Tamper-Evident FinOps Ledger:** Persist token usage and `Decimal`-calculated USD costs (`NUMERIC(18, 8)`) in PostgreSQL, chaining each record to the previous row's `SHA-256` hash (`prev_hash`) under a transactional advisory lock (`pg_advisory_xact_lock`) to preserve chain integrity under concurrency.

## Consequences
- Concurrent requests cannot bypass tenant quotas or fork the audit hash chain.
- Any post-hoc modification of historical cost or PII counts in PostgreSQL is immediately detected by `GET /v1/audit/verify`.
- Local development and unit tests seamlessly fall back to in-memory implementations when Redis or PostgreSQL are unavailable.