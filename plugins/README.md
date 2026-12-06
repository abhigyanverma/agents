Drop custom agent modules here (mounted read-only at /app/plugins and added to
`sys.path`). Register them with a manifest in `config/agents/<id>.yaml` whose
`entrypoint` is `your_module:YourAgent`. See docs/adding-an-agent.md.
