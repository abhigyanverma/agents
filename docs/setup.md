# Local development

## Run with Docker (recommended)

```bash
cp .env.example .env
docker compose up -d --build                     # dashboard: http://127.0.0.1:8090
docker compose logs -f agentplat                 # JSON logs
docker compose --profile observability up -d     # + Prometheus :9090, Grafana :3300
```

The compose file runs the container as uid/gid 1000, the owner of `./data` on this laptop.
If your uid differs, set `AGENTPLAT_UID` and `AGENTPLAT_GID` in `.env`.

To point the finance agent at a Money app running on the laptop, set
`MONEY_API_URL=http://host.docker.internal:3001` in `.env`.

## Tests, lint and types (no local Python needed)

```bash
docker build -f Dockerfile.dev -t agentplat-dev .
alias dev='docker run --rm --user $(id -u):$(id -g) -e HOME=/tmp -v "$PWD":/src -w /src agentplat-dev'
dev pytest -q                 # ~110 tests, ~15 s, fully offline (HTTP, LLM and Slack are mocked)
dev ruff check src tests && dev ruff format --check src tests
dev mypy
```

Tests marked `live` (opt-in: `pytest -m live`) hit real feeds.

## CLI

Run each command inside the container: `docker compose exec agentplat agentplat <cmd>`.

| Command | |
|---|---|
| `list` | Agents, schedules, next runs |
| `run <agent> [--mode daily] [--param k=v]` | Run once in the foreground and print the result JSON |
| `check-config` | Validate every YAML manifest and the provider config |
| `providers [--ping]` | Model eligibility (key, quota, cooldown). `--ping` sends a one-token request to each model. |
| `migrate` | Apply Alembic migrations (`serve --migrate` does this at start) |
| `backup` · `restore FILE` | Online SQLite backup; restore with an integrity check |
| `export DIR [--include-private]` | JSONL dump. Portfolio snapshots are excluded unless asked. |
| `retention` | Apply retention now (it also runs daily at 04:15) |

## Updating dependencies

Edit `pyproject.toml`, then regenerate both lock files:

```bash
dev pip-compile --generate-hashes --strip-extras --extra otel -o requirements.lock pyproject.toml
dev pip-compile --allow-unsafe --generate-hashes --strip-extras --extra otel --extra dev -o requirements-dev.lock pyproject.toml
```

The image installs with `--require-hashes`, so a tampered or unpinned package fails the build.

## Schema changes

Change `src/agentplat/db/models.py`, then autogenerate a revision:

```bash
dev sh -c "DATABASE_URL=sqlite:////tmp/a.db agentplat migrate && DATABASE_URL=sqlite:////tmp/a.db alembic revision --autogenerate -m 'describe change'"
```

Review the generated file: SQLite uses batch mode for ALTERs.
