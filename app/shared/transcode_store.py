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

from . import publication_archive as archive
from . import sqlite_snapshots as snapshots
from .library_receipt import transferred
from .subtitle_service import load_subtitle_settings
from .transcode_output import published_output_matches
from .transcode_storage import artifact_record


TERMINAL = {"worker_done", "failed", "cancelled"}
_FIELDS = frozenset("""
    id task_id av_id input_path output_path temporary_path target_codec target_encoder encoder_profile
    status progress progress_percent duration processed_seconds frame created_at updated_at
    started_at finished_at returncode error_code publication worker_id output_sha256 estimated_bytes protocol_version
    library_receipt
""".split())
_LOG = logging.getLogger(__name__)


def _receipt(job: dict[str, Any]) -> dict[str, Any]:
    data = {key: job[key] for key in _FIELDS if key in job}
    # Exception text can contain the entire command, request URL or credentials.
    if job["status"] == "failed":
        data["error"] = data["message"] = {
            "worker_output_unconfirmed": "发布后的成品已变更或不可见，请核对文件",
            "worker_interrupted": "接收端重启，任务已中断，请核对临时文件后重试",
            "output_conflict": "目标文件已存在，未覆盖，请核对文件后重试",
            "input_unavailable": "无法读取输入文件大小，未启动转码",
            "disk_space_low": "磁盘剩余空间不足，请清理空间后重试",
            "disk_unavailable": "无法读取磁盘剩余空间，请检查挂载和权限",
            "invalid_output": "转码输出校验失败，未发布成品",
        }.get(job.get("error_code"), "转码失败，请检查接收端日志")
    elif job["status"] in TERMINAL:
        data["message"] = "转码完成" if job["status"] == "worker_done" else "转码已取消"
    return data


_SCHEMA = ("SELECT id, receipt FROM jobs LIMIT 0",)


def _pending_original(db, pending):
    """Check the unmodified success and the exact disposition seen in the preview."""
    row = db.execute("""SELECT j.receipt, a.original, a.reason, a.archived_at, a.closed_reason
                        FROM jobs j LEFT JOIN publication_archives a
                        ON a.seq=(SELECT MAX(seq) FROM publication_archives WHERE job_id=j.id)
                        WHERE j.id=?""", (pending["id"],)).fetchone()
    if row is None:
        raise ValueError("原始转码回执不存在")
    raw, previous, reason, archived_at, closed_reason = row
    original = json.loads(raw)
    archived = previous is not None and closed_reason is None
    restored = previous == raw and closed_reason == "restored"
    if (not isinstance(original, dict) or original.get("status") != "worker_done"
            or original.get("library_receipt") or pending.get("publication_recheck") is not True
            or _receipt(dict(original, status="failed", error_code="worker_output_unconfirmed")) != _receipt(pending)
            or archived != bool(pending.get("publication_archived"))
            or restored != bool(pending.get("publication_restored"))
            or archived and (previous != raw or reason != pending.get("publication_archive_reason")
                             or archived_at != pending.get("publication_archived_at"))):
        raise ValueError("原始转码回执或归档状态已变化")
    return original, raw


class TranscodeStore:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir.absolute() / "transcode_jobs.sqlite3"
        self.backup = self.path.with_suffix(".backup.sqlite3")
        self._started: set[str] = set()
        self._legacy = False
        self.health = {"status": "ok", "history_complete": True, "backup_ok": True, "bad_rows": 0}
        if ((self.path.exists() and snapshots.damaged(self.path, _SCHEMA))
                or (not self.path.exists() and any(p.exists() for p in snapshots.generations(self.path)))):
            self._recover()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
            archive.initialize(db)
            self._legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone() is None
            db.execute("CREATE TABLE IF NOT EXISTS artifacts (path TEXT PRIMARY KEY, record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS recovery (created REAL, source TEXT, quarantine TEXT)")
            if not any(row[1] == "snapshot" for row in db.execute("PRAGMA table_info(recovery)")):
                db.execute("ALTER TABLE recovery ADD COLUMN snapshot TEXT")
            event = db.execute("SELECT created,source,quarantine,snapshot FROM recovery ORDER BY rowid DESC LIMIT 1").fetchone()
            self.health["backup_count"] = sum(p.exists() for p in snapshots.generations(self.path))
            if event:
                self.health.update(status=event[1], recovered_at=event[0], quarantine=event[2], restored_from=event[3] or "", history_complete=False)

    def _recover(self) -> None:
        # Never replace a busy, read-only or temporarily unreachable database.
        usable = snapshots.latest_valid(self.path, _SCHEMA)
        quarantine = self.path.with_name(f"transcode_jobs.{uuid.uuid4().hex}.corrupt")
        pending = self.path.with_name(f".restore-{uuid.uuid4().hex}.sqlite3")
        source = "restored" if usable else "rebuilt"
        try:
            if usable:
                shutil.copyfile(usable, pending)
            with closing(sqlite3.connect(pending)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS recovery (created REAL, source TEXT, quarantine TEXT)")
                if not any(row[1] == "snapshot" for row in db.execute("PRAGMA table_info(recovery)")):
                    db.execute("ALTER TABLE recovery ADD COLUMN snapshot TEXT")
                db.execute("INSERT INTO recovery VALUES (?,?,?,?)",
                           (time.time(), source, quarantine.name, usable.name if usable else ""))
            if snapshots.damaged(pending, _SCHEMA):
                raise sqlite3.DatabaseError("恢复快照校验失败")
            for index, candidate in enumerate(snapshots.generations(self.path), 1):
                if candidate == usable:
                    break
                if candidate.exists():
                    candidate.rename(quarantine.with_suffix(f".backup.{index}.corrupt"))
            snapshots.install_recovery(self.path, pending, quarantine)
        finally:
            pending.unlink(missing_ok=True)
        _LOG.warning("转码数据库已隔离，恢复方式 %s，保留文件 %s", source, quarantine.name)

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1)

    def _snapshot(self, db: sqlite3.Connection) -> None:
        try:
            snapshots.snapshot(db, self.path, _SCHEMA)
            self.health.update(backup_ok=True, backup_count=sum(p.exists() for p in snapshots.generations(self.path)))
        except (sqlite3.Error, OSError):
            self.health["backup_ok"] = False
            _LOG.exception("转码数据库备份失败，保留上次快照")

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
                db.execute("""UPDATE publication_archives SET closed_at=?, closed_reason='receipt_changed'
                              WHERE job_id=? AND closed_at IS NULL AND original<>?""",
                           (time.time(), job["id"], receipt))
                if artifact:
                    db.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?)",
                               (artifact["temporary_path"], json.dumps(artifact, ensure_ascii=False)))
                if removed:
                    archive.close(db, removed, "evicted")
                    db.executemany("DELETE FROM jobs WHERE id=?", [(key,) for key in removed])

            # Skip the frequent progress checkpoints.
            if job["status"] != "running" or job.get("publication") or job["id"] not in self._started:
                self._snapshot(db)
                if job["status"] == "running":
                    self._started.add(job["id"])
                else:
                    self._started.discard(job["id"])

    def set_historical_archive(self, jobs, archived, reason, observations):
        """All or none. This transaction never changes jobs, files or decode approval."""
        if (not jobs or type(archived) is not bool or not isinstance(reason, str)
                or reason not in (archive.REASONS if archived else {"restored"})):
            raise ValueError("请选择历史回执和有效的归档操作")
        now = time.time()
        with closing(self.connect()) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                for pending in jobs:
                    key = pending["id"]
                    if bool(pending.get("publication_archived")) == archived:
                        raise ValueError("历史回执归档状态已变化")
                    _, raw = _pending_original(db, pending)
                    if archived:
                        db.execute("""INSERT INTO publication_archives
                                      (job_id,original,observed,reason,archived_at) VALUES (?,?,?,?,?)""",
                                   (key, raw, json.dumps(observations[key]), reason, now))
                    else:
                        archive.close(db, [key], reason)
            self._snapshot(db)
        return now

    def rebind_historical_publication(self, pending, identity):
        """Only replace the file identity of the same durable success, with its audit in one transaction."""
        key = pending["id"]
        with closing(self.connect()) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if pending.get("publication_archived"):
                    raise ValueError("请先撤销历史回执归档")
                original, raw = _pending_original(db, pending)
                updated = dict(original, publication=identity)
                db.execute("CREATE TABLE IF NOT EXISTS publication_reviews "
                           "(job_id TEXT NOT NULL, checked_at REAL NOT NULL, original TEXT NOT NULL, current TEXT NOT NULL)")
                db.execute("INSERT INTO publication_reviews VALUES (?,?,?,?)",
                           (key, time.time(), raw, json.dumps(identity)))
                db.execute("UPDATE jobs SET receipt=? WHERE id=?",
                           (json.dumps(updated, ensure_ascii=False, allow_nan=False), key))
            self._snapshot(db)
        return updated

    def restore(self) -> dict[str, dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT j.id, j.receipt, a.original, a.observed, a.reason, a.archived_at,
                                        a.closed_reason
                                 FROM jobs j LEFT JOIN publication_archives a
                                 ON a.seq=(SELECT MAX(seq) FROM publication_archives WHERE job_id=j.id)""").fetchall()
        jobs = {}
        legacy_artifacts = []
        stale_archives = []
        roots = None
        for key, raw, archived_receipt, observed, reason, archived_at, closed_reason in rows:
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
                elif job.get("publication") and os.path.lexists(job["output_path"]):
                    job.update(status="failed", error_code="worker_output_unconfirmed")
                else:
                    job.update(status="failed", error_code="worker_interrupted")
                job.update(updated_at=now, finished_at=now)
                job = _receipt(job)
                self.save(job)
            elif job["status"] == "worker_done" and transferred(job):
                job["message"] = ("工作副本已清理" if job["library_receipt"]["phase"] == "released"
                                  else "已交接标准库")
            elif job["status"] == "worker_done" and job.get("publication") and not published_output_matches(job):
                # Keep the durable receipt intact if the share is only temporarily offline.
                job = _receipt({**job, "status": "failed", "error_code": "worker_output_unconfirmed"})
                # Ephemeral evidence from a *successful* durable receipt only. Never persist this
                # flag on failed jobs. An authenticated check for this exact job may verify the
                # bytes lazily instead of reading the entire historical share at startup.
                if job.get("task_id") and job.get("worker_id") and job.get("output_sha256"):
                    job["publication_recheck"] = True
            elif self._legacy and job["status"] != "worker_done":
                artifact = artifact_record(job)
                if artifact:
                    # Historical terminal jobs did not capture identity at exit.
                    artifact.pop("original_stamp", None)
                    legacy_artifacts.append((artifact["temporary_path"], json.dumps(artifact, ensure_ascii=False)))
            if closed_reason == "restored" and archived_receipt == raw and job.get("publication_recheck"):
                job["publication_restored"] = True
            elif archived_receipt is not None and closed_reason is None:
                if roots is None:
                    roots = load_subtitle_settings(self.path.parent).allowed_media_dirs
                if (archived_receipt == raw and job.get("publication_recheck") is True
                        and not job.get("library_receipt") and reason in archive.REASONS
                        and archive.still_matches(job, observed, roots)):
                    job.update(archive.flags(reason, archived_at))
                else:
                    stale_archives.append(key)
            jobs[key] = job
        if (self._legacy and rows) or stale_archives:
            with closing(self.connect()) as db:
                with db:
                    archive.close(db, stale_archives, "changed")
                    db.executemany("INSERT OR IGNORE INTO artifacts VALUES (?,?)", legacy_artifacts)
                self._snapshot(db)
        self._legacy = False
        return jobs
