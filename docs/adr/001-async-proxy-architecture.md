# ADR 001: Asynchronous Streaming Proxy with Shared Connection Pool

## Status
Accepted

## Context
AegisGate acts as a high-throughput reverse proxy between enterprise applications and upstream LLM providers. LLM responses are slow and often streamed via Server-Sent Events (SSE).

## Decision
- Use FastAPI with `httpx.AsyncClient` managed inside the application `lifespan`.
- Inject the `LLMProxyService` via `app.state` rather than instantiating HTTP clients per request.
- Stream SSE chunks directly with `aiter_bytes()` to avoid buffering full responses in memory.

## Consequences
- Eliminates repeated TCP/TLS handshakes and prevents socket exhaustion under high concurrency.
- Enables deterministic unit testing via `httpx.MockTransport` without live API calls.