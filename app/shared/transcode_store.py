"""Durable, bounded transcode receipts. Process handles and credentials stay in memory."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .transcode_output import published_output_matches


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
            "invalid_output": "转码输出校验失败，未发布成品",
        }.get(job.get("error_code"), "转码失败，请检查接收端日志")
    elif job["status"] in TERMINAL:
        data["message"] = "转码完成" if job["status"] == "worker_done" else "转码已取消"
    return data


class TranscodeStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "transcode_jobs.sqlite3"
        data_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")

    def save(self, job: dict[str, Any], removed: set[str] | None = None) -> None:
        receipt = json.dumps(_receipt(job), ensure_ascii=False, allow_nan=False)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?)", (job["id"], receipt))
                if removed:
                    db.executemany("DELETE FROM jobs WHERE id=?", [(key,) for key in removed])

    def restore(self) -> dict[str, dict[str, Any]]:
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id, receipt FROM jobs").fetchall()
        jobs = {}
        for key, raw in rows:
            try:
                job = json.loads(raw)
                if (not isinstance(job, dict) or job.get("id") != key
                        or job.get("status") not in TERMINAL | {"queued", "running", "cancelling"}
                        or not isinstance(job.get("output_path"), str)):
                    raise ValueError("invalid receipt")
                float(job.get("created_at") or 0)
                float(job.get("finished_at") or 0)
            except (ValueError, TypeError):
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
            jobs[key] = job
        return jobs
