# AegisGate

[![CI](https://github.com/izadyar-amirreza/aegisgate/actions/workflows/ci.yml/badge.svg)](https://github.com/izadyar-amirreza/aegisgate/actions/workflows/ci.yml)

An enterprise-grade, asynchronous AI Proxy Gateway built for GDPR/DSGVO compliance, multi-tenant traffic governance, upstream resilience, and tamper-evident FinOps auditing.

AegisGate sits transparently between internal applications and upstream LLM providers (OpenAI, OpenRouter, etc.) using an OpenAI-compatible `/v1/chat/completions` interface.

## Architecture

```mermaid
flowchart LR
    Client[Internal App / Tenant] -->|POST /v1/chat/completions| API[FastAPI Async Gateway]
    API --> RL[Atomic Rate Limiter<br/>Redis Lua]
    RL --> CB[Circuit Breaker<br/>CLOSED / OPEN / HALF_OPEN]
    CB --> Shield[GDPR PII Shield<br/>Mod-97 / ISO 7064 / Luhn]
    Shield <--> Vault[(Encrypted PII Vault<br/>Redis + Fernet TTL)]
    Shield -->|Redacted Prompt| Proxy[Async HTTPX Pool]
    Proxy <-->|JSON / SSE Stream| Upstream[Upstream LLM API]
    Proxy -->|StreamRehydrator| Client
    API --> Ledger[(FinOps & Audit Ledger<br/>PostgreSQL SHA-256 Chain)]
```

## Key Capabilities

- **GDPR / DSGVO PII Shield & Ephemeral Vault:** Mathematically validates German IBANs (ISO 13616 Mod-97), German Steuer-IDs (ISO 7064 Mod 11,10), credit cards (Luhn), emails, and German phone numbers before replacing them with consistent placeholders (`[IBAN_1]`). Original values are stored encrypted at rest with Fernet (`AES + HMAC`) in Redis with short TTLs.
- **Streaming SSE Rehydration:** `StreamRehydrator` buffers partial `[` placeholder tokens split across Server-Sent Events (SSE) chunks so clients receive seamlessly restored responses in real time.
- **Atomic Multi-Tenant Rate Limiting:** Sliding-window per-tenant (`X-Tenant-Id`) enforcement implemented as a single atomic Redis Lua script returning standard `429 Too Many Requests`, `X-RateLimit-*`, and `Retry-After` headers.
- **Upstream Circuit Breaker:** Protects gateway workers from cascading failures during upstream `5xx` or network outages while ignoring client `4xx` errors, with single-probe `HALF_OPEN` recovery.
- **FinOps & Tamper-Evident Audit Chain:** Calculates token spend using exact `Decimal` arithmetic (`NUMERIC(18, 8)`) and persists an immutable SHA-256 hash chain in PostgreSQL serialized via `pg_advisory_xact_lock`, verifiable via `GET /v1/audit/verify`.
- **Production Observability:** Emits zero-PII structured JSON access logs and exposes a Prometheus `/metrics` endpoint tracking per-tenant traffic, latency histograms, redacted PII entity counts, rate-limit blocks, and circuit-breaker rejections.

## Quick Start

### 1. Run Full Stack with Docker Compose (FastAPI + Redis + PostgreSQL)

```bash
cp .env.example .env
# Set UPSTREAM_API_KEY in .env
docker compose up --build -d
```

### 2. Local Development with `uv`

```bash
uv sync
cp .env.example .env
uv run uvicorn aegisgate.main:app --reload
```

*(When Redis or PostgreSQL are not running locally, AegisGate automatically falls back to in-memory implementations for fast local testing.)*

## API Endpoints & Headers

| Endpoint | Method | Purpose |
|---|---|---|
| `/health` | `GET` | Liveness check |
| `/metrics` | `GET` | Prometheus metrics endpoint for latency, traffic, PII counts, and resilience monitoring |
| `/v1/chat/completions` | `POST` | OpenAI-compatible JSON & SSE proxy with PII shield, rate limit, circuit breaker, and cost tracking |
| `/v1/finops/summary` | `GET` | Aggregated request, token, PII, and USD cost breakdown by tenant |
| `/v1/audit/verify` | `GET` | Verifies cryptographic integrity of the entire SHA-256 audit chain |

**Custom Response Headers:**
- `X-AegisGate-Request-Id` — Unique correlation ID per request
- `X-AegisGate-PII-Redacted` — Count of sensitive entities redacted before upstream dispatch
- `X-AegisGate-Cost-USD` — Exact `Decimal` cost recorded for the request
- `X-RateLimit-Limit` / `X-RateLimit-Remaining` / `Retry-After` — Tenant quota status

## Quality Gates

```bash
uv run ruff check .
uv run mypy src tests
uv run pytest -v
```

## Architecture Decision Records (ADRs)

- [ADR 001: Async Proxy Architecture](docs/adr/001-async-proxy-architecture.md)
- [ADR 002: GDPR/DSGVO PII Shield and Encrypted Ephemeral Vault](docs/adr/002-gdpr-pii-shield-and-vault.md)
- [ADR 003: Resilience and Tamper-Evident FinOps Audit Ledger](docs/adr/003-resilience-and-finops-audit-ledger.md)