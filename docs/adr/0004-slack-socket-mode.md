# ADR 0004: Slack Socket Mode

**Status:** accepted · 2026-12

## Context
Slash commands and buttons need Slack to reach the platform. With the Events API, that
means a public HTTPS Request URL, which on the Pi would be another route on the Cloudflare
tunnel, plus signature verification and a different setup on the laptop.

## Decision
- Use Socket Mode: `slack-bolt` opens an outbound WebSocket using an app-level token (`xapp-`).
- Outgoing messages still use the Web API with the bot token.
- Inbound commands are idempotent through the `slack_events` ledger, because Slack retries.

## Consequences
- **Good:** no inbound exposure, an identical setup everywhere, and no tunnel change.
- **Bad:** Socket Mode apps can't be listed in the Slack Marketplace, which doesn't matter here. If the socket drops, the SDK reconnects; while it's down, digests still go out through the Web API and only commands are affected. `slack_socket_connected` exposes this.
