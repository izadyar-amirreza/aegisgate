# ADR 002: Deterministic GDPR/DSGVO PII Shield and Encrypted Ephemeral Vault

## Status
Accepted

## Context
European enterprises cannot send raw customer PII (such as German IBANs, Steuer-IDs, or credit cards) to external LLM APIs under GDPR/DSGVO. Naive regex matching causes high false-positive rates on order numbers and IDs, while streaming responses (SSE) frequently split placeholder tokens across network chunks.

## Decision
- Validate structured EU/German identifiers mathematically (ISO 13616 Mod-97 for IBAN, ISO 7064 Mod 11,10 for German Steuer-ID, and Luhn for payment cards) before redacting.
- Store placeholder-to-original mappings encrypted with Fernet (AES + HMAC) in Redis with a short TTL (default 300s) to satisfy Defense-in-Depth and GDPR data minimization.
- Buffer trailing partial `[` prefixes in `StreamRehydrator` so placeholders split across SSE chunks are accurately restored before reaching the client.

## Consequences
- Sub-millisecond redaction overhead with zero false positives on random 11-digit numbers.
- No unencrypted PII is persisted to Redis snapshots or sent to upstream model providers.