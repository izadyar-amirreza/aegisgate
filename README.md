# AegisGate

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