"""Command line: ``agentplat <command>``.

serve           run the API, dashboard, scheduler and Slack socket
migrate         apply database migrations (alembic upgrade head)
list            list agents and their health
run AGENT       run one agent now, in the foreground (--mode, --param k=v)
check-config    validate every YAML file and report problems
providers       show LLM model availability; --ping makes one tiny call per model
backup          write a consistent SQLite backup to data/backups
restore FILE    restore a backup (stop the app first)
export DIR      export tables as JSON Lines (--include-private for finance)
retention       apply retention policies now
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agentplat.core.observability import configure_logging
from agentplat.settings import get_settings


def _platform(create_schema: bool = False):
    from agentplat.core.platform import Platform

    return Platform(get_settings(), create_schema=create_schema)


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from agentplat.web.app import create_app

    s = get_settings()
    if args.migrate:
        cmd_migrate(args)
    uvicorn.run(create_app(s), host=s.http_host, port=s.http_port, log_config=None, access_log=False)
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", get_settings().database_url)
    get_settings().ensure_dirs()
    command.upgrade(cfg, "head")
    print("database at head")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    p = _platform()
    for h in p.health.all():
        spec = p.registry.snapshot.specs.get(h.agent_id)
        print(f"{h.agent_id:<12} {h.status:<9} {spec.name if spec else '':<36} {h.reason}")
    for f, e in p.registry.snapshot.errors.items():
        print(f"INVALID  {f}: {e}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    p = _platform()
    params: dict[str, str] = dict(kv.split("=", 1) for kv in args.param or [])
    if args.mode:
        params["mode"] = args.mode
    exec_id = p.runtime.run_sync(args.agent, trigger="manual", params=params)
    if not exec_id:
        print(f"not run: {p.runtime.can_run(args.agent)[1]}")
        return 2
    from agentplat.db.models import Execution

    with p.db.session() as s:
        ex = s.get(Execution, exec_id)
        assert ex is not None
        print(
            json.dumps(
                {
                    "execution_id": ex.id,
                    "status": ex.status,
                    "summary": ex.summary,
                    "error": ex.error,
                    "counters": ex.counters,
                    "llm_calls": ex.llm_calls,
                    "tokens": ex.tokens_in + ex.tokens_out,
                    "duration_ms": ex.duration_ms,
                },
                indent=2,
            )
        )
        return 0 if ex.status == "success" else 1


def cmd_check(args: argparse.Namespace) -> int:
    from agentplat.llm.registry import LLMRegistry
    from agentplat.settings import PlatformConfig

    s = get_settings()
    ok = True
    try:
        PlatformConfig.load(s.config_dir)
        print("platform.yaml   ok")
    except Exception as e:
        ok = False
        print(f"platform.yaml   INVALID: {e}")
    try:
        reg = LLMRegistry.load(s.config_dir)
        print(f"providers.yaml  ok ({len(reg.models)} models, routes: {', '.join(reg.routes)})")
    except Exception as e:
        ok = False
        print(f"providers.yaml  INVALID: {e}")
    from agentplat.core.registry import AgentRegistry

    snap = AgentRegistry(s.config_dir, s.plugins_dir).snapshot
    for aid, spec in snap.specs.items():
        try:
            AgentRegistry._resolve(spec.entrypoint)(spec)
            print(f"agents/{aid:<9} ok")
        except Exception as e:
            ok = False
            print(f"agents/{aid:<9} INVALID config: {e}")
    for f, msg in snap.errors.items():
        ok = False
        print(f"agents/{f} INVALID: {msg}")
    return 0 if ok else 1


def cmd_providers(args: argparse.Namespace) -> int:
    from pydantic import BaseModel

    p = _platform()
    for m in p.llm.status():
        print(
            f"{m['model_id']:<26} {m['provider']:<11} {'available' if m['available'] else 'unavailable':<12} "
            f"{m['used_today']:>4}/{m['rpd'] or '-':<6} {m['reason']}"
        )
    if args.ping:

        class Pong(BaseModel):
            ok: bool

        for mid in p.llm.registry.models:
            if not p.llm.eligibility(mid)[0]:
                continue
            route = f"_ping_{mid}"
            p.llm.registry.routes[route] = [mid]
            try:
                r = p.llm.complete(
                    task="ping",
                    route=route,
                    use_cache=False,
                    schema=Pong,
                    max_tokens=20,
                    messages=[{"role": "user", "content": 'Reply with {"ok": true} as JSON.'}],
                )
                print(f"  ping {mid}: ok ({r.latency_ms} ms)")
            except Exception as e:
                print(f"  ping {mid}: FAILED {e}")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    path = _platform().maintenance.backup(Path(args.dest) if args.dest else None)
    print(path or "no backup (non-SQLite database)")
    return 0 if path else 1


def cmd_restore(args: argparse.Namespace) -> int:
    from agentplat.core.maintenance import Maintenance

    url = get_settings().database_url
    if not url.startswith("sqlite:///"):
        print("restore supports SQLite only; use pg_restore for PostgreSQL")
        return 1
    Maintenance.restore(Path(args.file), Path(url.removeprefix("sqlite:///")))
    print("restored; previous database kept as *.pre-restore")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    for f in _platform().maintenance.export(Path(args.dir), include_private=args.include_private):
        print(f)
    return 0


def cmd_retention(args: argparse.Namespace) -> int:
    print(json.dumps(_platform().maintenance.retention(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    s = get_settings()
    configure_logging(s.log_level, s.log_format)
    ap = argparse.ArgumentParser(
        prog="agentplat", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve")
    sp.add_argument("--migrate", action="store_true", help="apply migrations before starting")
    sp.set_defaults(fn=cmd_serve)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    rp = sub.add_parser("run")
    rp.add_argument("agent")
    rp.add_argument("--mode")
    rp.add_argument("--param", action="append", help="k=v, repeatable")
    rp.set_defaults(fn=cmd_run)
    sub.add_parser("check-config").set_defaults(fn=cmd_check)
    pp = sub.add_parser("providers")
    pp.add_argument("--ping", action="store_true")
    pp.set_defaults(fn=cmd_providers)
    bp = sub.add_parser("backup")
    bp.add_argument("--dest")
    bp.set_defaults(fn=cmd_backup)
    rs = sub.add_parser("restore")
    rs.add_argument("file")
    rs.set_defaults(fn=cmd_restore)
    ep = sub.add_parser("export")
    ep.add_argument("dir")
    ep.add_argument("--include-private", action="store_true")
    ep.set_defaults(fn=cmd_export)
    sub.add_parser("retention").set_defaults(fn=cmd_retention)
    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
