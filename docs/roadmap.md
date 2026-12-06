# Known limitations and roadmap

## Known limitations

- **Untested against live LLMs and Slack.** No keys or tokens were available at build time.
  The gateway and Slack layers are covered by mocked-transport tests, and every agent was
  run live in degraded or dry-run mode. Model IDs in `providers.yaml` may have changed:
  run `agentplat providers --ping` first.
- **Not run on the Pi yet.** The image is multi-arch and CI builds arm64, but memory and
  timing on the actual Pi are unmeasured.
- **Shopping is feed- and page-based.** It uses no retailer APIs. Amazon is excluded (its
  Conditions of Use forbid automated access), so are pages that block bots. "% off" claims
  in deal feeds are reported as **unverified**. Price drops are judged only against our own
  recorded history, which needs a few days to build up.
- **Finance depends on Money's data freshness.** NAVs and RSU prices are whatever Money last
  stored. The agent flags stale data and never estimates. Quotes are delayed (Yahoo).
- **Reading and news sources are fixed lists in YAML.** Reddit needs OAuth credentials, and
  Google News, DesiDime and VentureBeat blocked or rate-limited the probe, so they are off by
  default.
- **Single user.** The authorisation model is a Slack allow-list. Money's agent endpoint
  serves one configured user.
- A run missed while the container was down for more than an hour is skipped, not caught up
  ([ADR 0002](adr/0002-apscheduler.md)).

## Next

1. Fill in credentials, run `providers --ping`, and tune the prompts on real output for a week.
2. Commit the Money endpoint and deploy both to the Pi
   ([deployment-raspberry-pi.md](deployment-raspberry-pi.md)).
3. Off-box backup sync.
4. A morning **briefing** that composes the news, finance and reading outputs into one
   message (the `briefing` channel exists).
5. Optional LLM commentary for finance through a provider explicitly cleared as `private_ok`,
   such as a local model, only if you authorise it.
6. Price history charts per watched product on the dashboard.
7. Ask-the-archive: a Slack command that answers questions over the stored news and reading
   items (FTS retrieval, then a cited LLM answer).
