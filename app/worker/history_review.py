"""Review durable historical successes on the publishing device, one original path at a time."""

from __future__ import annotations

import re
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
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
from .review_cache import ReviewCache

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


def _idle(service):
    if verifier.activity():
        return False
    with transcode.transcode_jobs_lock:
        if (transcode._executing or transcode._waiting or transcode._transcode_processes
                or any(j.get("status") not in transcode.TERMINAL for j in transcode.transcode_jobs.values())):
            return False
    return not any(j.status in {"queued", "running", "waiting", "translating", "translation_queued", "cancelling"}
                   for j in service.list_jobs())


def _work_copy(path):
    return any(p.name.lower() == "transcode" and p.parent.name.lower() == "processing"
               for p in Path(path).parents)


class HistoryReview:
    def __init__(self):
        self.lock = threading.RLock()
        self.plan = None
        self.state = "idle"
        self.stop = threading.Event()

    def activity(self):
        # Status polling must not wait behind an SMB lookup during a preview.
        plan = self.plan
        if self.state != "running" or not plan:
            return None
        return {key:plan[key] for key in ("current", "total", "done", "progress", "automatic")}

    def _view(self):
        plan = self.plan
        return dict(protocol_version=VERSION, worker_id=plan["device"], token=plan["token"],
                    state=self.state, expires=plan["expires"], paused=not worker_runtime_control.snapshot()["compute_enabled"],
                    extended=plan["extended"], automatic=plan["automatic"],
                    total=plan["total"], done=plan["done"], current=plan["current"], progress=plan["progress"],
                    rows=[dict(row) for row in plan["rows"].values()])

    def _preview(self, device, *, extended=False, automatic=False, get_subtitle_service=None):
        if automatic and (self.state == "running" or
                          self.state == "preview" and not self.plan["automatic"] and time.time() < self.plan["expires"]):
            raise HTTPException(409, "已有手动预览或核对任务")
        if self.state == "running":
            return self._view()
        runtime = worker_runtime_control.snapshot()
        cache = ReviewCache()
        service = None
        if automatic:
            if (not extended or not runtime["compute_enabled"] or not get_subtitle_service
                    or time.time() < cache.defer_until):
                raise HTTPException(409, "自动核对暂缓")
            service = get_subtitle_service()
            if not _idle(service):
                raise HTTPException(409, "算力端正在处理其他任务")
        jobs = transcode.historical_publications()
        if extended and not automatic:
            jobs.extend(transcode.historical_publications(archived=True))
        roots = _roots()
        rows, candidates, snapshots = {}, {}, {}
        cache.mismatches = {j["id"]: cache.mismatches[j["id"]] for j in jobs if j["id"] in cache.mismatches}
        for job in jobs:
            key = job["id"]
            result, stamp = _probe(job, device, roots)
            publication = job.get("publication")
            publication = publication if isinstance(publication, dict) else {}
            archived = job.get("publication_archived") is True
            mismatch = bool(stamp and cache.mismatches.get(key) == cache.key(job, stamp))
            retry = bool(stamp and key in cache.retries and cache.retries[key][0] == cache.key(job, stamp))
            protected = _work_copy(job["output_path"])
            archivable = (not archived and not protected and not mismatch and result in ("ready", "missing")
                          and transcode.history_available(job))
            snapshots[key] = (job, result, stamp)
            rows[key] = dict(job_id=key, task_id=job.get("task_id"), av_id=job.get("av_id") or "",
                             size=publication.get("size"), mtime_ns=publication.get("mtime_ns"),
                             output_path=job["output_path"], output_sha256=job.get("output_sha256"),
                             result="archived" if archived else result, archived=archived,
                             archived_at=job.get("publication_archived_at"), archive_reason=job.get("publication_archive_reason"),
                             restored=bool(job.get("publication_restored")), archivable=archivable,
                             source_result=result, previous_mismatch=mismatch, work_copy=protected)
            if (stamp and not archived and not (automatic and (mismatch or retry or protected))
                    and not (protected and not runtime["compute_enabled"])):
                candidates[key] = (job, stamp)
            rows[key]["deferred"] = retry
        self.plan = dict(device=device, roots=roots, runtime=runtime, token=uuid4().hex,
                         expires=time.time()+TTL, rows=rows, candidates=candidates,
                         snapshots=snapshots, extended=extended, automatic=automatic, service=service, cache=cache,
                         allow_paused=False, idle_check=0,
                         current="", progress=0, total=len(candidates), done=0)
        self.state = "preview"
        return self._view()

    def request(self, payload, *, get_subtitle_service=None):
        require_version(payload)
        device = worker_id()
        if not device or payload.get("worker_id") != device:
            raise HTTPException(409, "请重新核对算力端设备")
        with self.lock:
            action = payload.get("action")
            if action == "preview":
                return self._preview(device, extended=payload.get("extended") is True,
                                     automatic=payload.get("automatic") is True, get_subtitle_service=get_subtitle_service)
            plan = self.plan
            if not plan or payload.get("token") != plan["token"] or device != plan["device"]:
                raise HTTPException(409, "核对范围已变化，请重新预览")
            if action == "status":
                return self._view()
            if action == "cancel":
                if self.state == "running":
                    self.stop.set()
                    plan["cache"].defer_until = time.time() + 86400
                    plan["cache"].save()
                return self._view()
            if action not in ("start", "archive", "restore") or payload.get("confirmed") is not True:
                raise HTTPException(400, "请明确确认批量内容核对")
            ids = payload.get("ids")
            if (self.state != "preview"
                    or time.time() >= plan["expires"] or plan["roots"] != _roots()
                    or worker_runtime_control.snapshot() != plan["runtime"]
                    or not isinstance(ids, list) or not ids or not all(isinstance(k, str) for k in ids)
                    or len(ids) != len(set(ids)) or not set(ids) <= plan["rows"].keys()
                    or (payload.get("automatic") is True) != plan["automatic"]):
                raise HTTPException(409, "试算已变化或已有核对任务，请重新预览")
            if action in ("archive", "restore"):
                return self._archive(plan, ids, action, payload.get("reason"))
            allow_paused = (not plan["automatic"] and plan["extended"] and payload.get("allow_paused") is True)
            if not plan["runtime"]["compute_enabled"] and not allow_paused:
                raise HTTPException(409, "暂停期间请单独确认核对，不必恢复接单")
            if (not set(ids) <= plan["candidates"].keys()
                    or plan["automatic"] and not _idle(plan["service"])):
                raise HTTPException(409, "算力端正忙或可核对范围已变化")
            plan["allow_paused"] = allow_paused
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

    def _archive(self, plan, ids, action, reason):
        archive = action == "archive"
        if not plan["extended"] or (plan["automatic"] and (not archive or reason not in ("superseded", "trashed"))):
            raise HTTPException(409, "请重新预览后确认归档范围")
        if not plan["automatic"]:
            reason = "manual" if archive else "restored"
        jobs, stamps = [], {}
        for key in ids:
            row = plan["rows"][key]
            job, result, stamp = plan["snapshots"][key]
            if (archive and (not row["archivable"] or
                             plan["automatic"] and (row["restored"] or result != "missing")
                             or _probe(job, plan["device"], plan["roots"]) != (result, stamp))
                    or not archive and not row["archived"]):
                raise HTTPException(409, "文件或记录变化，请重新预览")
            jobs.append(job)
            stamps[key] = stamp

        @contextmanager
        def commit_guard():
            # Do not delay pause acknowledgement for the network file probes above.
            with worker_runtime_control.enabled_section() as enabled:
                if (plan["runtime"] != worker_runtime_control.snapshot() or _roots() != plan["roots"]
                        or worker_id() != plan["device"] or time.time() >= plan["expires"]
                        or plan["automatic"] and (not enabled or not _idle(plan["service"]))):
                    raise HTTPException(409, "核对范围已变化，请重新预览")
                yield

        try:
            transcode.set_historical_archive(jobs, archive, reason, expected_stamps=stamps if archive else None,
                                             commit_guard=commit_guard)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(409, "无法确认当前回执，请重新预览") from exc
        self.state = "done"
        return self._view()

    def _interrupted(self, plan, *, force=False):
        if self.stop.is_set() or worker_runtime_control.snapshot() != plan["runtime"]:
            return True
        if plan["automatic"] and (force or time.monotonic() >= plan["idle_check"]):
            plan["idle_check"] = time.monotonic() + 1
            return not _idle(plan["service"])
        return False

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
        if _roots() != plan["roots"] or _probe(job, plan["device"], plan["roots"]) != ("ready", stamp):
            return "changed"
        with self.lock, worker_runtime_control.enabled_section() as enabled:
            if (not enabled and not plan["allow_paused"]) or self._interrupted(plan, force=True):
                return "stopped"
            cache = plan["cache"]
            if digest != job["output_sha256"]:
                cache.mismatches[key] = cache.key(job, stamp)
                cache.save()
                return "mismatch"
            transcode.confirm_historical_publication(job, stamp, digest)
            retried = cache.retries.pop(key, None)
            if cache.mismatches.pop(key, None) or retried:
                cache.save()
        return "verified"

    def _run(self, plan, ids):
        try:
            for key in ids:
                if self._interrupted(plan, force=True):
                    break
                with self.lock:
                    plan.update(current=key, progress=0)
                try:
                    result = self._verify(plan, key)
                except (ValueError, OSError, sqlite3.Error, HTTPException):
                    result = "stopped" if self._interrupted(plan, force=True) else "retry"
                with self.lock:
                    plan["rows"][key]["result"] = result
                    if plan["automatic"] and result in ("retry", "changed"):
                        job, stamp = plan["candidates"][key]
                        cache = plan["cache"]
                        cache.retries[key] = [cache.key(job, stamp), time.time() + 21600]
                        cache.save()
                    if result == "stopped":
                        break
                    plan["done"] += 1
        finally:
            with self.lock:
                plan.update(current="", progress=0)
                self.state = "done" if plan["done"] == len(ids) else "stopped"


history_review = HistoryReview()
