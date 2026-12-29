"""Review durable historical successes on the publishing device, one original path at a time."""

from __future__ import annotations

import re
import sqlite3
import stat
import threading
import time
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from ..shared import transcode
from ..shared.av1_validation import DecodeVerifier, verifier
from ..shared.compute_protocol import VERSION, require_version
from ..shared.path_policy import require_path_within
from ..shared.runtime import settings, worker_id
from ..shared.subtitle_service import load_subtitle_settings
from ..shared.transcode_output import output_digest
from .runtime import worker_runtime_control

TTL = 1800


def _roots():
    return tuple(load_subtitle_settings(settings()[2]).allowed_media_dirs)


def _probe(job, device, roots):
    """Only a receipt supplies a path. A missing share is never proof of a missing file."""
    original = job.get("publication") or {}
    path = Path(job["output_path"])
    if (not device or job.get("worker_id") != device or not job.get("task_id") or not job.get("id")
            or not re.fullmatch(r"[0-9a-f]{64}", job.get("output_sha256") or "")
            or not isinstance(original, dict) or type(original.get("size")) is not int or original["size"] <= 0
            or type(original.get("mtime_ns")) is not int or not path.is_absolute() or ".." in path.parts):
        return "conflict", None
    root = next((r for r in roots if path.is_relative_to(r) and path != r), None)
    if not root:
        return "mapping", None
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            return "offline", None
        if require_path_within(path, [root], "历史成品") != root.resolve() / path.relative_to(root):
            return "conflict", None
    except OSError:
        return "offline", None
    except (ValueError, RuntimeError):
        return "mapping", None
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
                or info.st_size != original["size"] or info.st_mtime_ns != original["mtime_ns"]):
            return "changed", None
        if not transcode.history_available(job):
            return "conflict", None
        return "ready", DecodeVerifier.stamp(path)
    except FileNotFoundError:
        try:
            return ("missing" if root.is_dir() else "offline"), None
        except OSError:
            return "offline", None
    except OSError:
        return "offline", None
    except ValueError:
        return "changed", None


class HistoryReview:
    def __init__(self):
        self.lock = threading.RLock()
        self.plan = None
        self.state = "idle"
        self.stop = threading.Event()

    def activity(self):
        with self.lock:
            if self.state != "running":
                return None
            return {key:self.plan[key] for key in ("current", "total", "done", "progress")}

    def _view(self):
        plan = self.plan
        return dict(protocol_version=VERSION, worker_id=plan["device"], token=plan["token"],
                    state=self.state, expires=plan["expires"], paused=not worker_runtime_control.snapshot()["compute_enabled"],
                    total=plan["total"], done=plan["done"], current=plan["current"], progress=plan["progress"],
                    rows=[dict(row) for row in plan["rows"].values()])

    def _preview(self, device):
        if self.state == "running":
            return self._view()
        jobs = transcode.historical_publications()
        roots = _roots()
        rows, candidates = {}, {}
        runtime = worker_runtime_control.snapshot()
        for job in jobs:
            key = job["id"]
            result, stamp = _probe(job, device, roots)
            publication = job.get("publication")
            publication = publication if isinstance(publication, dict) else {}
            rows[key] = dict(job_id=key, task_id=job.get("task_id"), av_id=job.get("av_id") or "",
                             size=publication.get("size"), mtime_ns=publication.get("mtime_ns"),
                             output_path=job["output_path"], output_sha256=job.get("output_sha256"), result=result)
            if stamp:
                candidates[key] = (job, stamp)
        self.plan = dict(device=device, roots=roots, runtime=runtime, token=uuid4().hex,
                         expires=time.time()+TTL, rows=rows, candidates=candidates,
                         current="", progress=0, total=len(candidates), done=0)
        self.state = "preview"
        return self._view()

    def request(self, payload):
        require_version(payload)
        device = worker_id()
        if not device or payload.get("worker_id") != device:
            raise HTTPException(409, "请重新核对算力端设备")
        with self.lock:
            action = payload.get("action")
            if action == "preview":
                return self._preview(device)
            plan = self.plan
            if not plan or payload.get("token") != plan["token"] or device != plan["device"]:
                raise HTTPException(409, "核对范围已变化，请重新预览")
            if action == "status":
                return self._view()
            if action == "cancel":
                if self.state == "running":
                    self.stop.set()
                return self._view()
            if action != "start" or payload.get("confirmed") is not True:
                raise HTTPException(400, "请明确确认批量内容核对")
            if not worker_runtime_control.snapshot()["compute_enabled"]:
                raise HTTPException(409, "算力已暂停，恢复接单后请重新预览")
            ids = payload.get("ids")
            if (self.state != "preview"
                    or time.time() >= plan["expires"] or plan["roots"] != _roots()
                    or worker_runtime_control.snapshot() != plan["runtime"]
                    or not isinstance(ids, list) or not ids or not all(isinstance(k, str) for k in ids)
                    or len(ids) != len(set(ids)) or not set(ids) <= plan["candidates"].keys()):
                raise HTTPException(409, "试算已变化或已有核对任务，请重新预览")
            self.stop.clear()
            self.state = "running"
            plan["total"] = len(ids)
            for key in plan["candidates"].keys() - set(ids):
                plan["rows"][key]["result"] = "excluded"
            thread = threading.Thread(target=self._run, args=(plan, ids), name="history-review", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                self.state = "stopped"
                raise HTTPException(503, "暂时无法启动核对任务")
            return self._view()

    def _interrupted(self, plan):
        return self.stop.is_set() or worker_runtime_control.snapshot() != plan["runtime"]

    def _verify(self, plan, key):
        job, stamp = plan["candidates"][key]
        if _roots() != plan["roots"] or worker_id() != plan["device"]:
            return "conflict"
        result, current = _probe(job, plan["device"], plan["roots"])
        if result != "ready" or current != stamp:
            return result if result != "ready" else "changed"
        if verifier.activity():
            return "busy"
        if self._interrupted(plan):
            return "stopped"

        def progress(value):
            with self.lock:
                plan["progress"] = value

        digest = output_digest(Path(job["output_path"]), lambda: self._interrupted(plan), progress=progress)
        if digest != job["output_sha256"]:
            return "mismatch"
        if _roots() != plan["roots"] or _probe(job, plan["device"], plan["roots"]) != ("ready", stamp):
            return "changed"
        with self.lock, worker_runtime_control.enabled_section() as enabled:
            if not enabled or self._interrupted(plan):
                return "stopped"
            transcode.confirm_historical_publication(job, stamp, digest)
        return "verified"

    def _run(self, plan, ids):
        try:
            for key in ids:
                if self._interrupted(plan):
                    break
                with self.lock:
                    plan.update(current=key, progress=0)
                try:
                    result = self._verify(plan, key)
                except (ValueError, OSError, sqlite3.Error, HTTPException):
                    result = "stopped" if self._interrupted(plan) else "retry"
                with self.lock:
                    plan["rows"][key]["result"] = result
                    if result == "stopped":
                        break
                    plan["done"] += 1
        finally:
            with self.lock:
                plan.update(current="", progress=0)
                self.state = "done" if plan["done"] == len(ids) else "stopped"


history_review = HistoryReview()
