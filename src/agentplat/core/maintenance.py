"""Retention, backups, restore and export."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, inspect, select, text

from agentplat.db import models as M
from agentplat.db.models import utcnow

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

log = logging.getLogger(__name__)


class Maintenance:
    def __init__(self, platform: Platform) -> None:
        self.platform = platform

    # ------------------------------------------------------------------ retention
    def retention(self) -> dict[str, int]:
        r = self.platform.config.retention
        now = utcnow()
        removed: dict[str, int] = {}
        with self.platform.db.session() as s:

            def purge(name: str, stmt: Any) -> None:
                removed[name] = s.execute(stmt).rowcount or 0  # type: ignore[attr-defined]

            purge(
                "execution_events",
                delete(M.ExecutionEvent).where(M.ExecutionEvent.ts < now - timedelta(days=r.events_days)),
            )
            old_exec = select(M.Execution.id).where(
                M.Execution.queued_at < now - timedelta(days=r.executions_days)
            )
            purge(
                "execution_events_orphans",
                delete(M.ExecutionEvent).where(M.ExecutionEvent.execution_id.in_(old_exec)),
            )
            purge(
                "executions",
                delete(M.Execution).where(M.Execution.queued_at < now - timedelta(days=r.executions_days)),
            )
            purge("llm_calls", delete(M.LLMCall).where(M.LLMCall.ts < now - timedelta(days=r.llm_calls_days)))
            purge("llm_cache", delete(M.LLMCache).where(M.LLMCache.expires_at < now))
            purge(
                "notifications",
                delete(M.Notification).where(M.Notification.ts < now - timedelta(days=r.notifications_days)),
            )
            purge("slack_events", delete(M.SlackEvent).where(M.SlackEvent.ts < now - timedelta(days=7)))
            cutoff = now - timedelta(days=r.news_days)
            purge("news_articles", delete(M.NewsArticle).where(M.NewsArticle.fetched_at < cutoff))
            purge(
                "news_clusters",
                delete(M.NewsCluster).where(
                    M.NewsCluster.last_updated < cutoff,
                    ~M.NewsCluster.id.in_(
                        select(M.NewsArticle.cluster_id).where(M.NewsArticle.cluster_id.isnot(None))
                    ),
                ),
            )
            purge("deals", delete(M.Deal).where(M.Deal.seen_at < now - timedelta(days=r.deals_days)))
            purge(
                "price_points",
                delete(M.PricePoint).where(M.PricePoint.ts < now - timedelta(days=r.price_points_days)),
            )
            # Reading candidates never acted on fall out after 60 days; history (read/saved/dismissed) is kept.
            purge(
                "reading_candidates",
                delete(M.ReadingItem).where(
                    M.ReadingItem.status == "candidate",
                    M.ReadingItem.discovered_at < now - timedelta(days=60),
                ),
            )
        if self.platform.db.is_sqlite:
            with self.platform.db.engine.connect() as c:
                c.execute(text("PRAGMA optimize"))
                c.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
        log.info("retention complete", extra={"data": removed})
        return removed

    # ------------------------------------------------------------------ backup
    def _sqlite_path(self) -> Path | None:
        url = self.platform.db.url
        if not url.startswith("sqlite:///") or ":memory:" in url:
            return None
        return Path(url.removeprefix("sqlite:///"))

    def backup(self, dest_dir: Path | None = None) -> Path | None:
        """Consistent online backup via SQLite's backup API (safe while the app writes)."""
        src = self._sqlite_path()
        if src is None:
            log.warning("backup: non-SQLite database; use pg_dump (see docs/operations.md)")
            return None
        dest_dir = dest_dir or self.platform.settings.data_dir / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = dest_dir / f"agentplat-{stamp}.db"
        with sqlite3.connect(src) as source, sqlite3.connect(dest) as target:
            source.backup(target)
        with sqlite3.connect(dest) as check:
            ok = check.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            dest.unlink(missing_ok=True)
            raise RuntimeError(f"backup integrity check failed: {ok}")
        keep = self.platform.config.backup.keep
        backups = sorted(dest_dir.glob("agentplat-*.db"))
        for old in backups[:-keep] if keep > 0 else []:
            old.unlink(missing_ok=True)
        log.info("backup written to %s", dest)
        return dest

    @staticmethod
    def restore(backup_file: Path, db_path: Path) -> None:
        """Offline restore: stop the app first. Keeps the current DB as *.pre-restore."""
        with sqlite3.connect(backup_file) as check:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("backup file failed integrity check")
        if db_path.exists():
            shutil.copy2(db_path, db_path.with_suffix(".pre-restore"))
        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        shutil.copy2(backup_file, db_path)

    # ------------------------------------------------------------------ export
    def export(self, out_dir: Path, include_private: bool = False) -> list[Path]:
        """Export each table to JSON Lines. Finance snapshots only with include_private."""
        out_dir.mkdir(parents=True, exist_ok=True)
        written = []
        insp = inspect(self.platform.db.engine)
        with self.platform.db.engine.connect() as c:
            for table in M.Base.metadata.sorted_tables:
                if table.name in ("llm_cache",) or not insp.has_table(table.name):
                    continue
                if table.name == "portfolio_snapshots" and not include_private:
                    continue
                path = out_dir / f"{table.name}.jsonl"
                with path.open("w", encoding="utf-8") as fh:
                    for row in c.execute(table.select()):
                        fh.write(json.dumps(dict(row._mapping), default=str, ensure_ascii=False) + "\n")
                written.append(path)
        return written
