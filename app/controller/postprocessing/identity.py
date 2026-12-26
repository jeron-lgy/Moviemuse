"""Verify a published transcode across mounts, then guard local activation and cleanup."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Lock
from typing import Any

from ...shared.transcode_output import file_identity, output_digest as _digest
from ..path_mapping import rewrite_backend_path_to_console
from ..postprocess_service import PostprocessService
from ..worker_binding import matches_receipt


_video_read = Lock()
_readers = BoundedSemaphore(2)


def output_digest(path: Path) -> str:
    """Bound I/O and serialize hashing, without holding the CPU slot while waiting for a disk."""
    if path.lstat().st_size < 32 * 1024 * 1024:
        return _digest(path)
    with _readers:
        before = _snapshot(path)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(4 * 1024 * 1024):
                with _video_read:
                    digest.update(chunk)
        if before != _snapshot(path):
            raise ValueError("计算内容摘要时成品发生变化")
        return digest.hexdigest()


def _snapshot(path: Path) -> dict[str, int]:
    return {**file_identity(path), "ctime_ns": path.lstat().st_ctime_ns}


@dataclass(frozen=True)
class VerifiedOutput:
    path: Path
    snapshot: dict[str, int]
    attempt: str
    moved: dict = field(default_factory=dict, compare=False, repr=False)

    def check(self, task: dict[str, Any], path: str) -> None:
        if (self.path != Path(path) or self.attempt != task["data"].get("worker_job_id", "")
                or _snapshot(self.path) != self.snapshot):
            raise ValueError("校验后成品发生变化")
        source = task["data"].get("source_identity")
        if source and file_identity(Path(task["input_path"])) != source:
            record = task["data"].get("instant_play") or {}
            if record.get("owner") and record.get("source") == task["input_path"]:
                from .instant_play import PlaybackLink
                from .standard import refresh
                # Within this single activation transaction, recheck immutable
                # identity every time. Rehash a migrated source once per change.
                slot = PlaybackLink(Path(record["source"]), Path(record["path"]))
                prior = self.moved.get(record["owner"]) or record
                self.moved[record["owner"]] = refresh(slot, prior, full=prior is record)
                return
            raise ValueError("派发后源文件发生变化")


def verify_output(task: dict[str, Any], path: str) -> VerifiedOutput | None:
    data = task.get("data") or {}
    receipt = data.get("worker_done") or {}
    planned = (data.get("worker_payload") or {}).get("console_output_path") or task.get("output_path")
    digest = receipt.get("output_sha256")
    attempt = data.get("worker_job_id", "")
    if not (receipt or data.get("worker_id") or attempt):
        return None
    output = Path(rewrite_backend_path_to_console(path) or task.get("output_path") or "")
    if planned and (output != Path(planned) or (task.get("output_path") and output != Path(task["output_path"]))):
        raise ValueError("成品路径与派发记录不一致")
    if data.get("worker_id") and not digest:
        raise ValueError("接收端未提供发布摘要")
    if not digest:
        # A pre-upgrade receipt has no portable content proof.
        return None
    if (not matches_receipt(task, receipt) or (attempt and receipt.get("job_id") != attempt)
            or (receipt.get("task_id") and receipt["task_id"] != task["id"])):
        raise ValueError("成品回执不属于本次任务")
    proof = VerifiedOutput(output, _snapshot(output), attempt)
    # An asynchronous subtitle pass can outlive the original verification.
    # Size, mtime and even ctime may all survive a same-tick overwrite.
    # Share proof only within this activation, never across worker callbacks.
    if output_digest(output) != digest:
        raise ValueError("成品内容与接收端发布记录不一致")
    proof.check(task, str(output))
    return proof


def require_review(post: PostprocessService, task: dict[str, Any], reason: Exception, *,
                   activated: bool = False) -> dict[str, Any]:
    state = "completed" if activated else "failed"
    message = ("版本已激活，已停止清理" if activated else "未入库，已保留原文件") + "，请核对成品：" + str(reason)
    updated = post.update_task(task["id"], expected_status=task["status"], expected_updated_at=task["updated_at"],
                               status=state, error_code="worker_output_unconfirmed", error_message=message)
    if not updated:
        return {"status": "ignored", "reason": "status_changed"}
    post.add_event(task["id"], "warning", "worker_output_unconfirmed", message)
    return {"status": state, "reason": "worker_output_unconfirmed", "message": message}
