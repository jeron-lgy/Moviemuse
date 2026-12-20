"""Durable, bounded transcode receipts. Process handles and credentials stay in memory."""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .transcode_output import published_output_matches
from .transcode_storage import artifact_record


TERMINAL = {"worker_done", "failed", "cancelled"}
_FIELDS = frozenset("""
    id task_id av_id input_path output_path temporary_path target_codec target_encoder
    status progress progress_percent duration processed_seconds frame created_at updated_at
    started_at finished_at returncode error_code publication
""".split())
_LOG = logging.getLogger(__name__)


def _receipt(job: dict[str, Any]) -> dict[str, Any]:
    data = {key: job[key] for key in _FIELDS if key in job}
    # Exception text can contain the entire command, request URL or credentials.
    if job["status"] == "failed":
        data["error"] = data["message"] = {
            "worker_interrupted": "接收端重启，任务已中断，请核对临时文件后重试",
            "output_conflict": "目标文件已存在，未覆盖，请核对文件后重试",
            "disk_space_low": "磁盘剩余空间不足，请清理空间后重试",
            "disk_unavailable": "无法读取磁盘剩余空间，请检查挂载和权限",
            "invalid_output": "转码输出校验失败，未发布成品",
        }.get(job.get("error_code"), "转码失败，请检查接收端日志")
    elif job["status"] in TERMINAL:
        data["message"] = "转码完成" if job["status"] == "worker_done" else "转码已取消"
    return data


def _damaged(path: Path) -> bool:
    if path.stat().st_size == 0:
        return True
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                return True
            # A different database/schema is not evidence of corruption.
            db.execute("SELECT id, receipt FROM jobs LIMIT 0")
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in {11, 26}:  # SQLITE_CORRUPT / SQLITE_NOTADB
            return True
        raise
    return False


class TranscodeStore:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir.absolute() / "transcode_jobs.sqlite3"
        self.backup = self.path.with_suffix(".backup.sqlite3")
        self._started: set[str] = set()
        self._legacy = False
        self.health = {"status": "ok", "history_complete": True, "backup_ok": True, "bad_rows": 0}
        if (self.path.exists() and _damaged(self.path)) or (not self.path.exists() and self.backup.exists()):
            self._recover()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
            self._legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone() is None
            db.execute("CREATE TABLE IF NOT EXISTS artifacts (path TEXT PRIMARY KEY, record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS recovery (created REAL, source TEXT, quarantine TEXT)")
            event = db.execute("SELECT created,source,quarantine FROM recovery ORDER BY created DESC LIMIT 1").fetchone()
            if event:
                self.health.update(status=event[1], recovered_at=event[0], quarantine=event[2], history_complete=False)

    def _recover(self) -> None:
        # Never replace a busy, read-only or temporarily unreachable database.
        usable = self.backup.exists() and not _damaged(self.backup)
        quarantine = self.path.with_name(f"transcode_jobs.{uuid.uuid4().hex}.corrupt")
        pending = self.path.with_name(f".restore-{uuid.uuid4().hex}.sqlite3")
        if usable:
            shutil.copyfile(self.backup, pending)
        source = "restored" if usable else "rebuilt"
        if not usable and self.backup.exists():
            self.backup.rename(quarantine.with_suffix(".backup.corrupt"))
        with closing(sqlite3.connect(pending)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS recovery (created REAL, source TEXT, quarantine TEXT)")
            db.execute("INSERT INTO recovery VALUES (?,?,?)", (time.time(), source, quarantine.name))
        if _damaged(pending):
            raise sqlite3.DatabaseError("恢复快照校验失败")
        for suffix in ("-wal", "-shm", "-journal", ""):
            old = Path(str(self.path) + suffix)
            if old.exists():
                old.rename(Path(str(quarantine) + suffix))
        os.replace(pending, self.path)
        _LOG.warning("转码数据库已隔离，恢复方式 %s，保留文件 %s", source, quarantine.name)

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1)

    def _snapshot(self, db: sqlite3.Connection) -> None:
        pending = self.backup.with_name(f".backup-{uuid.uuid4().hex}.tmp")
        def stop_if_busy(status, remaining, total):
            if status in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
                raise sqlite3.OperationalError("转码任务库暂时锁定")

        try:
            with closing(sqlite3.connect(pending)) as dest:
                db.backup(dest, progress=stop_if_busy)
            if _damaged(pending):
                raise sqlite3.DatabaseError("转码数据库快照校验失败")
            os.replace(pending, self.backup)
            self.health["backup_ok"] = True
        except (sqlite3.Error, OSError):
            self.health["backup_ok"] = False
            _LOG.exception("转码数据库备份失败，保留上次快照")
        finally:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("未能清理未完成的数据库快照")

    def artifacts(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("SELECT path,record FROM artifacts ORDER BY rowid DESC").fetchall()
        records = []
        for path, raw in rows:
            try:
                record = json.loads(raw)
                if (not isinstance(record, dict) or record.get("temporary_path") != path
                        or not all(isinstance(record.get(k), str) for k in ("id", "task_id", "input_path", "output_path", "status"))):
                    raise ValueError()
                records.append(record)
            except (ValueError, TypeError):
                _LOG.warning("跳过损坏的异常文件记录")
        return records

    def forget_artifact(self, path: str) -> None:
        with closing(self.connect()) as db:
            with db:
                db.execute("DELETE FROM artifacts WHERE path=?", (path,))
            self._snapshot(db)

    def save(self, job: dict[str, Any], removed: set[str] | None = None) -> None:
        receipt = json.dumps(_receipt(job), ensure_ascii=False, allow_nan=False)
        with closing(self.connect()) as db:
            artifact = artifact_record(job)
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?)", (job["id"], receipt))
                if artifact:
                    db.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?)",
                               (artifact["temporary_path"], json.dumps(artifact, ensure_ascii=False)))
                if removed:
                    db.executemany("DELETE FROM jobs WHERE id=?", [(key,) for key in removed])

            # Skip the frequent progress checkpoints.
            if job["status"] != "running" or job.get("publication") or job["id"] not in self._started:
                self._snapshot(db)
                if job["status"] == "running":
                    self._started.add(job["id"])
                else:
                    self._started.discard(job["id"])

    def restore(self) -> dict[str, dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("SELECT id, receipt FROM jobs").fetchall()
        jobs = {}
        legacy_artifacts = []
        for key, raw in rows:
            try:
                job = json.loads(raw)
                if (not isinstance(job, dict) or job.get("id") != key
                        or job.get("status") not in TERMINAL | {"queued", "running", "cancelling"}
                        or not isinstance(job.get("output_path"), str)
                        or not isinstance(job.get("temporary_path", ""), str)
                        or not isinstance(job.get("input_path", ""), str)):
                    raise ValueError("invalid receipt")
                float(job.get("created_at") or 0)
                float(job.get("finished_at") or 0)
            except (ValueError, TypeError):
                self.health["bad_rows"] += 1
                self.health["history_complete"] = False
                _LOG.warning("跳过损坏的转码任务记录 %s", key)
                continue
            if job["status"] not in TERMINAL:
                now = time.time()
                if job["status"] == "running" and published_output_matches(job):
                    job.update(status="worker_done", progress=1, progress_percent=100, returncode=0)
                else:
                    job.update(status="failed", error_code="worker_interrupted")
                job.update(updated_at=now, finished_at=now)
                job = _receipt(job)
                self.save(job)
            elif self._legacy and job["status"] != "worker_done":
                artifact = artifact_record(job)
                if artifact:
                    # Historical terminal jobs did not capture identity at exit.
                    artifact.pop("original_stamp", None)
                    legacy_artifacts.append((artifact["temporary_path"], json.dumps(artifact, ensure_ascii=False)))
            jobs[key] = job
        if self._legacy and rows:
            with closing(self.connect()) as db:
                with db:
                    db.executemany("INSERT OR IGNORE INTO artifacts VALUES (?,?)", legacy_artifacts)
                self._snapshot(db)
        self._legacy = False
        return jobs
