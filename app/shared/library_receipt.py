"""Transfer custody of one finished standard-library output. Never delete on the Worker."""
from __future__ import annotations

import math
import re
import time
from pathlib import Path

from .transcode_output import file_identity


def _binding(job):
    path = Path(job["output_path"])
    if (path.parent.parent.name != "transcode" or path.parent.parent.parent.name != "processing"
            or not re.fullmatch(r"mm(?:std|dev)-[0-9a-f]{16}", path.parent.name)
            or path.stem != job.get("av_id") or path.suffix not in (".mp4", ".mkv")
            or not re.fullmatch(r"[0-9a-f]{64}", job.get("output_sha256") or "")
            or not job.get("worker_id") or not job.get("task_id") or not job.get("id")
            or not isinstance(job.get("publication"), dict)
            or type(job["publication"].get("size")) is not int or job["publication"]["size"] <= 0):
        raise ValueError("缺少标准库成品凭据")
    return dict(run=path.parent.name, job_id=job["id"], task_id=job["task_id"], worker_id=job["worker_id"],
                output_sha256=job["output_sha256"], size=job["publication"]["size"])


def _proof(job, receipt):
    binding = _binding(job)
    when = receipt.get("confirmed_at")
    if (any(receipt.get(k) != v for k, v in binding.items())
            or type(when) not in (int, float) or not math.isfinite(when) or not 0 < when <= time.time() + 300
            or not re.fullmatch(r"[0-9a-fA-F-]{32,36}", receipt.get("item_id") or "")):
        raise ValueError("入库回执与算力任务不一致")
    return dict(binding, confirmed_at=when, item_id=receipt["item_id"])


def transferred(job):
    """After handoff the controller independently guards the work copy and library asset."""
    receipt = job.get("library_receipt")
    if not isinstance(receipt, dict) or receipt.get("phase") not in {"archived", "releasing", "released"}:
        return False
    try:
        return bool(_proof(job, receipt))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def next_receipt(job, payload):
    if (job.get("status") != "worker_done" and not (
            job.get("status") == "failed" and job.get("error_code") == "worker_output_unconfirmed"
            and job.get("publication_recheck") is True)):
        raise ValueError("仅可交接成功完工的回执")
    proof = _proof(job, payload)
    old = job.get("library_receipt")
    if old is not None and (not transferred(job) or _proof(job, old) != proof):
        raise ValueError("已有其他版本的交接凭证")
    before = old["phase"] if old else ""
    phase = payload.get("phase")
    if before and before == phase:
        return job
    if phase not in {"archived", "releasing", "released"} or {
            "": "archived", "archived": "releasing", "releasing": "released"}.get(before) != phase:
        raise ValueError("入库交接顺序不符")
    path = Path(job["output_path"])
    result = dict(job)
    if phase == "released":
        # A disconnected share must not masquerade as successful deletion.
        path.parent.stat()
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("工作副本仍在")
    else:
        stamp = file_identity(path)
        if (path.lstat().st_nlink != 1 or stamp["size"] != proof["size"]
                or stamp["mtime_ns"] != job["publication"].get("mtime_ns")
                or file_identity(path) != stamp):
            raise ValueError("工作副本已变化")
        result["publication"] = stamp
    result.update(status="worker_done", message="已交接标准库" if phase != "released" else "工作副本已清理",
                  library_receipt=dict(proof, phase=phase))
    for key in ("publication_recheck", "error_code", "error"):
        result.pop(key, None)
    return result
