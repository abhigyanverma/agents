# ADR 0003: Our own OpenAI-compatible gateway instead of LiteLLM

**Status:** accepted · 2026-12

## Context
We need fallback across free tiers (Groq, Gemini, OpenRouter, Cloudflare), each with
different RPM/RPD limits and different data-use terms. We also need per-call records for
the dashboard and hard guarantees that private data never reaches a provider that trains on
prompts. LiteLLM covers routing, but:

- its proxy is a separate service with its own database;
- the library is a large dependency tree that pins many SDKs;
- its rate limiting doesn't know about *daily* free-tier quotas that must survive restarts.

## Decision
- All four providers expose OpenAI-compatible `/chat/completions`, so the gateway is about 600 lines on `httpx`. It handles:
  - ordered routes with per-model RPM/RPD counted from the `llm_calls` table;
  - cooldowns that honour `Retry-After`;
  - privacy and training gates;
  - JSON-schema validation with one repair attempt;
  - a response cache;
  - a record in `llm_calls` and Prometheus for every attempt.
- Agents request tasks, never models.

## Consequences
- **Good:** quotas survive restarts, and privacy is enforced in one place and tested. There are no extra services and every call can be traced.
- **Bad:** we maintain provider quirks ourselves, such as Cloudflare's lack of JSON mode, and model IDs change. Run `agentplat providers --ping` after editing `providers.yaml`.
