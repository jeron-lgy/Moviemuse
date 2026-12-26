"""Reconcile Worker results and missing jobs before processing the ready queue."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from ...shared.compute_protocol import incompatibility
from ..dependencies import ComputeGateway, ControllerServices
from ..postprocess_service import queue_resume_time
from ..subscriptions.library import SubscriptionLibrary
from ..subscriptions.wash import WashRequests
from ..worker_binding import matches_node
from ..worker_results import (
    observe_unconfirmed_stop,
    worker_snapshot,
    VALIDATION_STATES,
    guarded_activation,
    local_step_active,
    task_version_active,
    request_task_stop,
    worker_done_output_path,
    worker_done_payload,
    worker_job_matches_task,
    worker_numeric_value,
    worker_transcode_job_done,
    transcode_attempt,
    worker_accepting,
    worker_online,
    worker_failure_code,
)
from .activation import MediaActivation
from .downloads import DownloadMonitor
from .queue import TaskQueue, can_overlap_subtitles


TRANSCODE_STATES = ["sent_to_worker", "transcoding"]
INTERRUPTIBLE_STATES = sorted(VALIDATION_STATES | {"dispatching"})


def _guard(task: dict[str, Any]) -> dict[str, Any]:
    return {"expected_status": task["status"], "expected_updated_at": task["updated_at"]}


def _publication_pending(task, job):
    """A lost callback across an SMB migration still requires guarded_activation's full digest."""
    data = task["data"]
    record = data.get("instant_play") or {}
    sent = data.get("worker_payload") or {}
    return bool(job.get("status") == "failed" and job.get("error_code") == "worker_output_unconfirmed"
                and job.get("publication_recheck") is True and record.get("owner")
                and job.get("target_codec") == "av1" and job.get("task_id") == task["id"]
                and job.get("id") and job["id"] == data.get("worker_job_id")
                and job.get("worker_id") and job["worker_id"] == data.get("worker_id")
                and re.fullmatch("[0-9a-f]{64}", job.get("output_sha256") or "")
                and record.get("source") == task["input_path"] == sent.get("console_input_path")
                and sent.get("console_output_path") == task["output_path"]
                and job.get("output_path") and job["output_path"] == sent.get("output_path"))


@dataclass(frozen=True)
class TaskRecovery:
    services: ControllerServices
    compute: ComputeGateway
    downloads: DownloadMonitor
    media_activation: MediaActivation
    subscription_library: SubscriptionLibrary
    task_queue: TaskQueue
    validate_and_activate_postprocess_task: Callable[..., dict[str, Any]]
    wash_requests: WashRequests

    def refresh_worker_queue_readiness(self, worker_status: dict[str, Any] | None = None) -> dict[str, Any]:
        post = self.services.postprocess()
        status_payload = worker_status or self.compute.status()
        online = worker_accepting(status_payload)
        waiting = post.list_tasks(statuses=["waiting_worker"], limit=None, automatic_only=True)
        promoted: list[str] = []
        if online:
            blocked = post.dispatch_conflicts()
            for task in waiting:
                task_id = str(task.get("id") or "")
                if task_id in blocked:
                    continue
                held_item = self.task_queue.hold_postprocess_task_missing_input(task)
                if held_item:
                    continue
                if not post.update_task(task_id, **_guard(task), status="ready_to_run", error_code="", error_message=""):
                    continue
                post.add_event(task_id, "info", "worker_ready", "算力端在线，任务已进入可执行队列")
                promoted.append(task_id)
        return {"online": online, "checked": len(waiting), "promoted": promoted, "worker_status": status_payload}

    def poll_postprocess_once(self) -> dict[str, Any]:
        self._recover_interrupted()
        qb_result = self.downloads.poll_qb_postprocess_once()
        worker_status = self.compute.status()
        subtitle_result = self.poll_subtitles(worker_status)
        wash_sync_result = self.wash_requests.sync_completed_wash_postprocess_tasks()
        queue_result: dict[str, Any] | None = None
        post = self.services.postprocess()
        post_settings = post.get_settings()
        recovered_finished, recovered_missing = self.sync_worker(worker_status)
        worker_queue = self.refresh_worker_queue_readiness(worker_status)
        if bool(post_settings.get("worker_auto_run")):
            candidates = post.list_tasks(statuses=["waiting_worker", "ready_to_run"], limit=1,
                                         order="asc", automatic_only=True)
            if candidates:
                queue_result = self.task_queue.run_postprocess_queue()
                self.services.log("info", "postprocess", "后处理队列自动执行已处理", {
                    "stage": "postprocess_queue_auto_run",
                    "status": queue_result.get("status"),
                    "updated": queue_result.get("updated"),
                })
        subscription_states_synced = self.subscription_library.sync_subscription_postprocess_states()
        return {
            "qb": qb_result,
            "subtitle": subtitle_result,
            "wash_sync": wash_sync_result,
            "worker_finished_recovery": recovered_finished,
            "worker_missing_recovery": recovered_missing,
            "worker_queue": worker_queue,
            "queue_auto_run": queue_result,
            "subscription_states_synced": subscription_states_synced,
        }

    def poll_subtitles(self, status: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        if self.compute.backend_url() and not worker_online(status):
            for task in post.list_tasks(statuses=["subtitle_processing"], limit=None):
                self._observe(task, "offline", "算力端断线，保留字幕任务等待重连")
            return {"checked": 0, "results": [], "offline": True}
        result = self.media_activation.poll_subtitle_postprocess_once(status)
        for task in post.list_tasks(statuses=["subtitle_processing"], limit=None):
            if not matches_node(task, self.compute, status, subtitle=True):
                self._observe(task, "worker_changed", "请连接原接收端，继续核对字幕任务")
                continue
            job = task["data"].get("subtitle_status") or {}
            if job.get("id") and job["id"] == task["data"].get("subtitle_job_id"):
                self._track_progress(task, job)
        return result

    def recover_on_startup(self) -> None:
        """Run once on the controller poll thread before normal scheduling."""
        self._recover_interrupted(startup=True)
        self.maintain_worker()

    def recover_standard(self, jobs: list[dict[str, Any]]) -> None:
        """Only reconcile interrupted local work for this journal's existing bindings."""
        post = self.services.postprocess()
        owned = set()
        for job in jobs:
            if job["phase"] != "processing":
                continue
            task = post.get_task(job["task"])
            if not task or task["status"] not in INTERRUPTIBLE_STATES:
                continue
            instant = task["data"].get("instant_play") or {}
            kind = "standard_upgrade" if job.get("upgrade") else "subscription"
            if (task["task_type"] == kind and task["av_id"] == job["av"]
                    and task["torrent_hash"] == job["hash"] and instant.get("run") == job["run"]
                    and instant.get("owner") == job["record"]["owner"]
                    and (post.get_qb_torrent(job["hash"]) or {}).get("task_id") == task["id"]):
                owned.add(task["id"])
        if owned:
            self._recover_interrupted(startup=True, task_ids=owned)

    def _recover_interrupted(self, *, startup: bool = False, task_ids: set[str] | None = None) -> None:
        post = self.services.postprocess()
        cutoff = time.time() - max(120, int(os.getenv("POSTPROCESS_LOCAL_STEP_TIMEOUT_SECONDS", "1800")))
        for task in post.list_tasks(statuses=INTERRUPTIBLE_STATES, limit=None):
            task_id, data = task["id"], task["data"]
            if task_ids is not None and task_id not in task_ids:
                continue
            if local_step_active(task_id) or (not startup and task["updated_at"] > cutoff):
                continue
            if task["status"] == "dispatching" and data.get("pending_subtitle_for"):
                if post.update_task(task_id, **_guard(task), status="waiting_worker", error_code="", error_message=""):
                    post.add_event(task_id, "info", "subtitle_deferred", "重新核对转码成品后继续字幕")
                continue
            elif task["status"] == "dispatching" and transcode_attempt(task):
                fields = dict(status="sent_to_worker", error_code="worker_ack_pending", error_message="处理恢复中，等待核对派发结果")
            elif (task_ids is not None and task["status"] == "dispatching" and not data.get("worker_payload")
                  and task["output_path"] and not os.path.lexists(Path(task["output_path"]).parent)):
                fields = dict(status="waiting_worker", error_code="", error_message="派发前中断，重新核验文件")
            elif task["status"] == "worker_done" and data.get("worker_done"):
                payload = data["worker_done"]
                path = worker_done_output_path(payload, task)
                if path and Path(path).is_file() and payload.get("status") not in {"failed", "error"}:
                    if not post.update_task(task_id, **_guard(task), status="transcode_validating"):
                        continue
                    guarded_activation(post, self.validate_and_activate_postprocess_task, task_id,
                                       output_path=path, worker_result=payload,
                                       subtitle_path=str(payload.get("subtitle_path") or payload.get("srt_path") or ""))
                    continue
                fields = dict(status="failed", error_code="worker_done_output_missing", error_message="无法确认转码成品，请核对文件")
            else:
                # File copies, version switches and cleanup may have partially committed. Never replay them.
                if task_version_active(post, task):
                    fields = dict(status="completed", error_code="recovery_check_required",
                                  error_message="版本已激活，请核对媒体库刷新和清理结果")
                else:
                    fields = dict(status="failed", error_code="controller_interrupted",
                                  error_message="控制端处理已中断，请核对成品和任务记录后重试")
            if post.update_task(task_id, **_guard(task), **fields):
                post.add_event(task_id, "warning", "controller_restarted" if startup else "local_step_interrupted", fields["error_message"], {"previous": task["status"]})

    def maintain_worker(self) -> None:
        """Follow existing work and refill free slots during an explicit backlog import."""
        post = self.services.postprocess()
        self._recover_interrupted()
        status = {}
        if post.list_tasks(statuses=TRANSCODE_STATES + ["waiting_worker", "subtitle_processing", "cancel_pending"],
                           limit=1, automatic_only=True):
            status = self.compute.status()
            self.sync_worker(status)
            self.refresh_worker_queue_readiness(status)
            self.poll_subtitles(status)
        settings = post.get_settings()
        if not settings.get("worker_auto_run") or not self.services.subscriptions().get_settings().get("poll_enabled"):
            return
        active, limit = post.active_worker_count(), int(settings["max_concurrency"])
        if active < limit or (active == limit and can_overlap_subtitles(settings, status) and post.has_resumed_subtitle()):
            first = post.list_tasks(statuses=["ready_to_run"], order="asc", limit=1, automatic_only=True)
            if first and queue_resume_time(first[0]):
                self.task_queue.run_postprocess_queue()

    def worker_transcode_jobs(self, worker_status: dict[str, Any]) -> list[dict[str, Any]]:
        return worker_snapshot(self.compute, worker_status)[0]

    def sync_worker(self, status: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        post = self.services.postprocess()
        pending = post.list_tasks(statuses=["cancel_pending"], limit=None)
        snapshot = None
        online = worker_online(status)
        if pending and online:
            snapshot = worker_snapshot(self.compute, status)
        for task in pending:
            try:
                if not online:
                    if (task["data"].get("worker_sync") or {}).get("state") in {"cancel_missing", "cancel_unconfirmed"}:
                        observe_unconfirmed_stop(post, task)
                    continue
                updated = request_task_stop(post, self.compute, task, snapshot=snapshot, node_status=status)
            except HTTPException as exc:
                if exc.status_code == 409:
                    continue
                raise
            if updated["status"] == "ignored" and updated["error_code"] == "user_cancelled":
                if task.get("torrent_hash"):
                    post.update_qb_torrent(task["torrent_hash"], status="ignored")
                self.wash_requests.sync_wash_status_for_postprocess_task(task, "cancelled", "用户手动取消后处理任务")
        if not post.list_tasks(statuses=TRANSCODE_STATES, limit=1):
            return [], []
        if not online:
            for task in post.list_tasks(statuses=TRANSCODE_STATES, limit=None):
                error = incompatibility(status)
                self._observe(task, "incompatible" if error else "offline", error or "算力端断线，保留当前任务等待重连")
            return [], []
        snapshot = snapshot or worker_snapshot(self.compute, status)
        return (self.recover_finished_worker_jobs(status, snapshot),
                self.recover_missing_worker_jobs(status, snapshot))

    def recover_finished_worker_jobs(self, worker_status: dict[str, Any], snapshot=None) -> list[dict[str, Any]]:
        if not worker_online(worker_status):
            return []
        done_grace_seconds = max(0, int(os.getenv("POSTPROCESS_WORKER_DONE_GRACE_SECONDS", "15")))
        missing_fail_seconds = max(done_grace_seconds, int(os.getenv("POSTPROCESS_WORKER_DONE_MISSING_SECONDS", "300")))
        now = time.time()
        items = snapshot[0] if snapshot is not None else self.worker_transcode_jobs(worker_status)
        failures = {"failed", "error", "cancelled", "canceled"}
        jobs = [job for job in items if worker_transcode_job_done(job) or job.get("status") in failures]
        if not jobs:
            return []
        post = self.services.postprocess()
        recovered: list[dict[str, Any]] = []
        for task in post.list_tasks(statuses=TRANSCODE_STATES, limit=None):
            if not matches_node(task, self.compute, worker_status):
                self._observe(task, "worker_changed", "当前接收端与派发设备不符，请连接原设备，任务不会重复派发")
                continue
            job = next((item for item in jobs if worker_job_matches_task(item, task)), None)
            if not job:
                continue
            finished_at = worker_numeric_value(job.get("finished_at") or job.get("updated_at"))
            age = now - finished_at if finished_at else now - worker_numeric_value(task.get("updated_at") or task.get("created_at"))
            if age < done_grace_seconds:
                continue
            recheck = _publication_pending(task, job)
            if job.get("status") in failures and not recheck:
                message = str(job.get("error") or job.get("message") or "算力端任务已停止")
                failure = {key: job[key] for key in ("id", "status", "error_code", "temporary_path", "finished_at") if key in job}
                code = worker_failure_code(job)
                if job.get("output_sha256"):
                    failure["output_sha256"] = job["output_sha256"]
                if post.update_task(task["id"], **_guard(task), status="failed", error_code=code,
                                    error_message=message, data={"worker_sync": {}, "worker_result": failure}):
                    post.add_event(task["id"], "error", "worker_failed_recovered", message, {"worker_job_id": transcode_attempt(task)})
                    recovered.append({"task_id": task["id"], "status": "failed", "error": message})
                continue
            output_path = worker_done_output_path(job, task)
            data = task.get("data") if isinstance(task.get("data"), dict) else {}
            job_id = str(job.get("id") or job.get("job_id") or data.get("worker_job_id") or "")
            if not output_path or not Path(output_path).is_file():
                if age >= missing_fail_seconds:
                    message = f"算力端显示转码完成，但控制端找不到输出文件: {output_path or '未返回路径'}"
                    if not post.update_task(
                        str(task["id"]), **_guard(task),
                        status="failed",
                        error_code="worker_done_output_missing",
                        error_message=message,
                        data={"worker_done": worker_done_payload(job, task, output_path), "worker_done_missing_job_id": job_id},
                    ):
                        continue
                    post.add_event(str(task["id"]), "error", "worker_done_output_missing", "已完成的算力端任务缺少输出文件，任务已释放队列", {
                        "worker_job_id": job_id,
                        "output_path": output_path,
                        "age_seconds": round(age, 1),
                    })
                    recovered.append({"task_id": str(task["id"]), "status": "failed", "reason": "output_missing", "worker_job_id": job_id})
                elif data.get("worker_done_missing_job_id") != job_id:
                    post.update_task(str(task["id"]), **_guard(task), data={"worker_done_missing_job_id": job_id})
                    post.add_event(str(task["id"]), "warning", "worker_done_output_waiting", "算力端显示转码完成，等待输出文件可见", {
                        "worker_job_id": job_id,
                        "output_path": output_path,
                        "age_seconds": round(age, 1),
                    })
                continue
            payload = worker_done_payload(job, task, output_path)
            if recheck:
                payload.update(message="重启后重新核验已发布成品", recovered_by="publication_recheck")
            if not post.update_task(task["id"], **_guard(task), status="worker_done", error_code="", error_message="",
                                    data={"worker_done": payload, "worker_sync": {}}):
                continue
            post.add_event(str(task["id"]), "warning", "worker_done_recovered", "检测到算力端已完成但回调未收尾，自动进入校验", payload)
            result = guarded_activation(post, self.validate_and_activate_postprocess_task, task["id"],
                                        output_path=output_path, worker_result=payload)
            recovered.append({"task_id": task["id"], "status": result.get("status", "completed"), "worker_job_id": job_id})
        return recovered

    def _observe(self, task: dict[str, Any], state: str, message: str, *, progress=None, since=None) -> None:
        """Persist transitions and meaningful progress, not every poll or stderr heartbeat."""
        previous = task["data"].get("worker_sync") or {}
        if state == "worker_changed":
            key = "subtitle_worker_id" if task["status"] == "subtitle_processing" else "worker_id"
            device = task["data"].get(key)
            if device:
                message += f"（原设备 ID {device[:8]}）"
        if previous.get("state") == state and previous.get("progress") == progress:
            return
        post = self.services.postprocess()
        observation = {"state": state, "message": message, "since": since or time.time(), "progress": progress}
        fields = {}
        if state in {"active", "stalled"}:
            if task["error_code"] == "worker_ack_pending":
                fields.update(error_code="", error_message="")
            if task["status"] == "sent_to_worker" and progress and progress["status"] in {"running", "transcoding"}:
                fields["status"] = "transcoding"
        if not post.update_task(task["id"], **_guard(task), data={"worker_sync": observation}, **fields):
            return
        if previous.get("state") != state and (message or previous):
            post.add_event(task["id"], "warning" if message else "info", f"worker_sync_{state}",
                           message or "算力端任务已恢复同步", {"worker_job_id": transcode_attempt(task)})

    def _track_progress(self, task: dict[str, Any], job: dict[str, Any]) -> None:
        stall = max(60, int(os.getenv("POSTPROCESS_WORKER_STALL_SECONDS", "1800")))
        previous = task["data"].get("worker_sync") or {}
        progress = {key: job.get(key) for key in ("status", "progress", "progress_percent", "processed_seconds", "frame")}
        since = worker_numeric_value(previous.get("since"), time.time())
        if previous.get("progress") != progress:
            self._observe(task, "active", "", progress=progress)
        elif time.time() - since >= stall:
            self._observe(task, "stalled", "算力端任务长时间没有进度，请检查队列和执行日志", progress=progress, since=since)

    def recover_missing_worker_jobs(self, worker_status: dict[str, Any], snapshot=None) -> list[dict[str, Any]]:
        if not worker_online(worker_status):
            return []
        jobs, complete = snapshot if snapshot is not None else worker_snapshot(self.compute, worker_status)
        grace = max(10, int(os.getenv("POSTPROCESS_WORKER_MISSING_GRACE_SECONDS", "60")))
        post = self.services.postprocess()
        recovered = []
        now = time.time()
        for task in post.list_tasks(statuses=TRANSCODE_STATES, limit=None):
            attempt = transcode_attempt(task)
            previous = task["data"].get("worker_sync") or {}
            since = worker_numeric_value(previous.get("since"), now)
            if not matches_node(task, self.compute, worker_status):
                self._observe(task, "worker_changed", "当前接收端与派发设备不符，请连接原设备，任务不会重复派发")
                continue
            job = next((item for item in jobs if worker_job_matches_task(item, task)), None)
            if job:
                if job.get("status") in {"queued", "running", "transcoding"}:
                    self._track_progress(task, job)
                elif previous.get("state") in {"missing", "offline", "incompatible", "unconfirmed", "worker_changed"}:
                    self._observe(task, "active", "")
                continue
            if (any((item.get("id") or item.get("job_id")) == attempt for item in jobs)
                    or (worker_status.get("worker_id") and not task["data"].get("worker_id") and self.compute.backend_url())):
                self._observe(task, "unconfirmed", "无法确认原接收端或任务归属，请核对原设备")
                continue
            if not complete:
                self._observe(task, "unconfirmed", "算力端清单不完整，等待下次核对")
                continue
            if not attempt:
                self._observe(task, "unconfirmed", "缺少算力端任务 ID，请核对任务记录")
                continue
            if previous.get("state") != "missing":
                self._observe(task, "missing", "算力端暂未找到该任务，等待再次确认")
                continue
            if now - since < grace:
                continue
            # A recovered snapshot may predate the dispatch or its completion.
            # File presence alone proves neither success nor safety to overwrite it.
            if task.get("output_path") and Path(task["output_path"]).is_file():
                message = "算力端任务记录已丢失，但输出文件已存在，请核对成品后再重试"
                if post.update_task(task["id"], **_guard(task), status="failed", error_code="worker_output_unconfirmed",
                                    error_message=message, data={"worker_sync": {}}):
                    post.add_event(task["id"], "warning", "worker_output_unconfirmed", message, {"worker_job_id": attempt})
                    recovered.append({"task_id": task["id"], "status": "failed", "reason": "output_unconfirmed"})
                continue
            storage = (worker_status.get("transcode_jobs") or {}).get("storage") or {}
            if storage.get("history_complete") is False:
                message = "算力端恢复过任务库，无法核实本次执行，请核对文件后手动重试"
                if post.update_task(task["id"], **_guard(task), status="failed", error_code="worker_history_uncertain",
                                    error_message=message, data={"worker_sync": {}}):
                    post.add_event(task["id"], "warning", "worker_history_uncertain", message, {"worker_job_id": attempt})
                    recovered.append({"task_id": task["id"], "status": "failed", "reason": "history_uncertain"})
                continue
            if not post.update_task(
                task["id"], **_guard(task), status="ready_to_run", error_code="worker_job_missing",
                error_message="算力端多次确认任务丢失，已退回队列等待重新派发",
                data={"worker_job_id": "", "worker_result": {}, "worker_missing_job_id": attempt, "worker_sync": {}},
            ):
                continue
            post.add_event(task["id"], "warning", "worker_job_missing", "算力端找不到已派发的转码任务，已退回队列",
                           {"worker_job_id": attempt, "missing_seconds": round(now - since, 1)})
            recovered.append({"task_id": task["id"], "status": "ready_to_run", "missing_worker_job_id": attempt})
        return recovered

    def active_postprocess_worker_count(self) -> int:
        return self.services.postprocess().active_worker_count()
