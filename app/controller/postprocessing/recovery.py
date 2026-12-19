"""Reconcile Worker results and missing jobs before processing the ready queue."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..dependencies import ComputeGateway, ControllerServices
from ..subscriptions.library import SubscriptionLibrary
from ..subscriptions.wash import WashRequests
from ..worker_results import (
    WORKER_ACTIVE_TASK_STATUSES,
    worker_done_output_path,
    worker_done_payload,
    worker_job_matches_task,
    worker_numeric_value,
    worker_transcode_job_done,
    worker_transcode_job_ids,
)
from .activation import MediaActivation
from .downloads import DownloadMonitor
from .queue import TaskQueue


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
        online = bool(status_payload.get("online") or status_payload.get("status") == "ok")
        waiting = post.list_tasks(statuses=["waiting_worker"], limit=200)
        promoted: list[str] = []
        if online:
            for task in waiting:
                task_id = str(task.get("id") or "")
                held_item = self.task_queue.hold_postprocess_task_missing_input(task)
                if held_item:
                    continue
                post.update_task(task_id, status="ready_to_run", error_code="", error_message="")
                post.add_event(task_id, "info", "worker_ready", "算力端在线，任务已进入可执行队列", {"worker_status": status_payload})
                promoted.append(task_id)
        return {"online": online, "checked": len(waiting), "promoted": promoted, "worker_status": status_payload}

    def poll_postprocess_once(self) -> dict[str, Any]:
        qb_result = self.downloads.poll_qb_postprocess_once()
        subtitle_result = self.media_activation.poll_subtitle_postprocess_once()
        wash_sync_result = self.wash_requests.sync_completed_wash_postprocess_tasks()
        queue_result: dict[str, Any] | None = None
        post = self.services.postprocess()
        post_settings = post.get_settings()
        worker_status = self.compute.status()
        recovered_finished = self.recover_finished_worker_jobs(worker_status)
        recovered_missing = self.recover_missing_worker_jobs(worker_status) if bool(worker_status.get("online") or worker_status.get("status") == "ok") else []
        worker_queue = self.refresh_worker_queue_readiness(worker_status)
        if bool(post_settings.get("worker_auto_run")):
            candidates = post.list_tasks(statuses=["waiting_worker", "ready_to_run"], limit=1, order="asc")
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

    def worker_transcode_jobs(self, worker_status: dict[str, Any]) -> list[dict[str, Any]]:
        if self.compute.backend_url():
            payload, _ = self.compute.get_safe("/api/transcode/jobs?limit=500")
            if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
                return [item for item in payload["jobs"] if isinstance(item, dict)]
        transcode_jobs_info = worker_status.get("transcode_jobs") if isinstance(worker_status, dict) else {}
        items = transcode_jobs_info.get("items", []) if isinstance(transcode_jobs_info, dict) else []
        return [item for item in items if isinstance(item, dict)]

    def recover_finished_worker_jobs(self, worker_status: dict[str, Any]) -> list[dict[str, Any]]:
        if not bool(worker_status.get("online") or worker_status.get("status") == "ok"):
            return []
        done_grace_seconds = max(0, int(os.getenv("POSTPROCESS_WORKER_DONE_GRACE_SECONDS", "15")))
        missing_fail_seconds = max(done_grace_seconds, int(os.getenv("POSTPROCESS_WORKER_DONE_MISSING_SECONDS", "300")))
        now = time.time()
        jobs = [job for job in self.worker_transcode_jobs(worker_status) if worker_transcode_job_done(job)]
        if not jobs:
            return []
        post = self.services.postprocess()
        recovered: list[dict[str, Any]] = []
        for task in post.list_tasks(statuses=["sent_to_worker", "transcoding"], limit=500):
            job = next((item for item in jobs if worker_job_matches_task(item, task)), None)
            if not job:
                continue
            finished_at = worker_numeric_value(job.get("finished_at") or job.get("updated_at"))
            age = now - finished_at if finished_at else now - worker_numeric_value(task.get("updated_at") or task.get("created_at"))
            if age < done_grace_seconds:
                continue
            output_path = worker_done_output_path(job, task)
            data = task.get("data") if isinstance(task.get("data"), dict) else {}
            job_id = str(job.get("id") or job.get("job_id") or data.get("worker_job_id") or "")
            if not output_path or not Path(output_path).exists():
                if age >= missing_fail_seconds:
                    message = f"算力端显示转码完成，但控制端找不到输出文件: {output_path or '未返回路径'}"
                    post.update_task(
                        str(task["id"]),
                        status="failed",
                        error_code="worker_done_output_missing",
                        error_message=message,
                        data={"worker_done": worker_done_payload(job, task, output_path), "worker_done_missing_job_id": job_id},
                    )
                    post.add_event(str(task["id"]), "error", "worker_done_output_missing", "已完成的算力端任务缺少输出文件，任务已释放队列", {
                        "worker_job": job,
                        "output_path": output_path,
                        "age_seconds": round(age, 1),
                    })
                    recovered.append({"task_id": str(task["id"]), "status": "failed", "reason": "output_missing", "worker_job_id": job_id})
                elif data.get("worker_done_missing_job_id") != job_id:
                    post.update_task(str(task["id"]), data={"worker_done_missing_job_id": job_id})
                    post.add_event(str(task["id"]), "warning", "worker_done_output_waiting", "算力端显示转码完成，等待输出文件可见", {
                        "worker_job_id": job_id,
                        "output_path": output_path,
                        "age_seconds": round(age, 1),
                    })
                continue
            payload = worker_done_payload(job, task, output_path)
            post.update_task(str(task["id"]), status="worker_done", data={"worker_done": payload})
            post.add_event(str(task["id"]), "warning", "worker_done_recovered", "检测到算力端已完成但回调未收尾，自动进入校验", payload)
            try:
                result = self.validate_and_activate_postprocess_task(str(task["id"]), output_path=output_path, worker_result=payload)
                recovered.append({"task_id": str(task["id"]), "status": str(result.get("status") or "completed"), "worker_job_id": job_id})
            except Exception as exc:
                post.update_task(str(task["id"]), status="failed", error_code="worker_done_recovery_failed", error_message=str(exc), data={"worker_done": payload})
                post.add_event(str(task["id"]), "error", "worker_done_recovery_failed", "已完成转码任务自动收尾失败，任务已释放队列", {
                    "error": str(exc),
                    "worker_job": job,
                    "output_path": output_path,
                })
                recovered.append({"task_id": str(task["id"]), "status": "failed", "error": str(exc), "worker_job_id": job_id})
        return recovered

    def recover_missing_worker_jobs(self, worker_status: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.compute.backend_url() or not bool(worker_status.get("online") or worker_status.get("status") == "ok"):
            return []
        known_ids = worker_transcode_job_ids(worker_status)
        transcode_info = worker_status.get("transcode_jobs") if isinstance(worker_status, dict) else {}
        total = int((transcode_info or {}).get("total") or 0) if isinstance(transcode_info, dict) else 0
        if total and not known_ids:
            return []
        grace_seconds = max(10, int(os.getenv("POSTPROCESS_WORKER_MISSING_GRACE_SECONDS", "60")))
        now = time.time()
        post = self.services.postprocess()
        recovered: list[dict[str, Any]] = []
        for task in post.list_tasks(statuses=["sent_to_worker", "transcoding"], limit=500):
            data = task.get("data") if isinstance(task.get("data"), dict) else {}
            worker_result = data.get("worker_result") if isinstance(data.get("worker_result"), dict) else {}
            worker_job_id = str(data.get("worker_job_id") or worker_result.get("job_id") or "")
            age = now - float(task.get("updated_at") or task.get("created_at") or 0)
            if not worker_job_id or worker_job_id in known_ids or age < grace_seconds:
                continue
            post.update_task(
                str(task["id"]),
                status="ready_to_run",
                error_code="worker_job_missing",
                error_message="算力端重启或任务丢失，已退回队列等待重新派发",
                data={"worker_job_id": "", "worker_result": {}, "worker_missing_job_id": worker_job_id},
            )
            post.add_event(str(task["id"]), "warning", "worker_job_missing", "算力端找不到已派发的转码任务，已退回队列", {
                "worker_job_id": worker_job_id,
                "age_seconds": round(age, 1),
                "worker_transcode_total": total,
            })
            recovered.append({"task_id": str(task["id"]), "status": "ready_to_run", "missing_worker_job_id": worker_job_id})
        return recovered

    def active_postprocess_worker_count(self) -> int:
        return len(self.services.postprocess().list_tasks(statuses=sorted(WORKER_ACTIVE_TASK_STATUSES), limit=500))
