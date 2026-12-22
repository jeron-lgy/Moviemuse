"""Periodic controller snapshots and explicit offline recovery of subscriptions.sqlite3."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from ..shared import sqlite_snapshots as snapshots
from ..shared.transcode_storage import SpaceReservation, check_space

_INTERVAL = 6 * 3600
_SCHEMA = (
    "SELECT id, data FROM subscription_av LIMIT 0",
    "SELECT id, data FROM subscription_actress LIMIT 0",
    "SELECT key, value FROM subscription_settings LIMIT 0",
    "SELECT key, value FROM postprocess_settings LIMIT 0",
    "SELECT id, status, data_json FROM postprocess_tasks LIMIT 0",
    "SELECT id, path FROM media_versions LIMIT 0",
    "SELECT artifact_id, job_id FROM unconfirmed_products LIMIT 0",
)
_failures: set[Path] = set()


def check_before_start(data_dir: Path) -> None:
    path = data_dir.absolute() / "subscriptions.sqlite3"
    if not path.exists() and not any(p.exists() for p in snapshots.generations(path)):
        return
    if not path.exists() or snapshots.damaged(path, ()):
        raise sqlite3.DatabaseError("控制端数据库损坏或缺失，请停服后用 app.controller.database_backups 恢复")


def backup_if_due(path: Path, *, force: bool = False) -> None:
    """A backup failure must not terminate the polling loop."""
    path = path.absolute()
    try:
        latest = snapshots.generations(path)[0]
        if not force and latest.exists() and 0 <= time.time() - latest.stat().st_mtime < _INTERVAL:
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
            with SpaceReservation(size + (latest.stat().st_size if latest.exists() else 0)) as reservation:
                check_space(path, path.parent, reservation=reservation, database_only=True)
                snapshots.snapshot(db, path, _SCHEMA)
        _failures.discard(path)
    except (sqlite3.Error, OSError):
        if path not in _failures:
            logging.getLogger(__name__).exception("控制端快照写入失败，将在下次轮询时重试")
        _failures.add(path)


def backup_status(path: Path) -> dict[str, Any]:
    path = path.absolute()
    try:
        files = [p for p in snapshots.generations(path) if p.exists()]
        return {"backup_count": len(files), "backup_ok": path not in _failures,
                "latest_at": files[0].stat().st_mtime if files else 0}
    except OSError:
        return {"backup_count": 0, "backup_ok": False, "latest_at": 0}


def restore_offline(data_dir: Path) -> Path:
    """Never overwrite a healthy database, or silently create a blank one."""
    path = data_dir.absolute() / "subscriptions.sqlite3"
    if path.exists() and not snapshots.damaged(path, ()):
        raise ValueError("控制端数据库正常，已拒绝覆盖")
    source = snapshots.latest_valid(path, _SCHEMA)
    if not source:
        raise ValueError("未找到有效控制端快照，原文件未改动")
    quarantine = path.with_name(f"subscriptions.{uuid.uuid4().hex}.corrupt")
    pending = path.with_name(f".restore-{uuid.uuid4().hex}.sqlite3")
    try:
        shutil.copyfile(source, pending)
        now = time.time()
        with closing(sqlite3.connect(pending)) as db, db:
            for table, key in (("subscription_settings", "poll_enabled"), ("postprocess_settings", "worker_auto_run")):
                db.execute(f"INSERT OR REPLACE INTO {table}(key,value,updated_at) VALUES (?, 'false', ?)", (key, now))
            # A snapshot predates live executions. Never replay an old completion or
            # promote an apparently missing attempt on the first startup.
            for task_id, raw in db.execute("SELECT id,data_json FROM postprocess_tasks WHERE status='subtitle_processing'").fetchall():
                data = json.loads(raw)
                if data.get("subtitle_repair_only"):
                    data["subtitle_repair_only"] = False
                    db.execute("""
                        UPDATE postprocess_tasks SET status='completed', error_code='subtitle_poll_failed',
                            error_message='从快照恢复后已暂停字幕补做，原视频版本保持不变',
                            data_json=?, updated_at=?, finished_at=? WHERE id=?
                    """, (json.dumps(data, ensure_ascii=False), now, now, task_id))
            db.execute("""
                UPDATE postprocess_tasks SET status='failed', error_code='controller_interrupted',
                    error_message='已从控制端快照恢复，请核对接收端和文件后再操作', updated_at=?, finished_at=?
                WHERE status NOT IN ('completed','failed','ignored','expired','conflict')
            """, (now, now))
        if snapshots.damaged(pending, _SCHEMA):
            raise sqlite3.DatabaseError("控制端恢复文件校验失败")
        snapshots.install_recovery(path, pending, quarantine)
        return source
    finally:
        pending.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="离线恢复 MovieMuse 控制端任务与订阅库")
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--confirm-offline", required=True, action="store_true", help="确认已停止所有访问此数据目录的服务")
    args = parser.parse_args()
    source = restore_offline(args.data_dir)
    print(f"已使用 {source.name} 恢复。自动轮询和自动派发已关闭，请核对在途任务和媒体库。")


if __name__ == "__main__":
    main()
