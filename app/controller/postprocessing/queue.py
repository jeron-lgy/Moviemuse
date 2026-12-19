"""Claim tasks, enforce concurrency limits and roll back failed dispatches."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException

from ..dependencies import ComputeGateway, ControllerServices
from .dispatch import record_worker_offline


def effective_postprocess_worker_limit(settings_payload: dict[str, Any], worker_status: dict[str, Any]) -> int:
    requested = max(1, min(8, int(settings_payload.get("max_concurrency") or 1)))
    effective = worker_status.get("effective_config") if isinstance(worker_status, dict) else {}
    limits = effective.get("safe_limits") if isinstance(effective, dict) else {}
    try:
        worker_limit = max(1, int((limits or {}).get("transcode") or requested))
    except (TypeError, ValueError):
        worker_limit = requested
    return min(requested, worker_limit)


def postprocess_task_needs_worker(task: dict[str, Any], settings_payload: dict[str, Any]) -> bool:
    if bool(settings_payload.get("auto_transcode_enabled")):
        return True
    return bool(settings_payload.get("auto_subtitle_enabled")) and bool(task.get("needs_subtitle"))


RUNNABLE_POSTPROCESS_STATUSES = {"waiting_worker", "ready_to_run"}
MISSING_INPUT_POSTPROCESS_STATUS = "waiting_input"
DISPATCHING_POSTPROCESS_STATUS = "dispatching"


@dataclass(frozen=True)
class TaskQueue:
    services: ControllerServices
    compute: ComputeGateway
    active_postprocess_worker_count: Callable[[], int]
    dispatch_postprocess_task: Callable[[dict[str, Any]], dict[str, Any]]
    recover_finished_worker_jobs: Callable[[dict[str, Any]], list[dict[str, Any]]]
    recover_missing_worker_jobs: Callable[[dict[str, Any]], list[dict[str, Any]]]

    def rollback_postprocess_dispatch(self, task_id: str, exc: Exception, message_prefix: str = "算力端派发失败") -> dict[str, object]:
        post = self.services.postprocess()
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        message = f"{message_prefix}: {detail}" if detail else message_prefix
        task = post.update_task(
            task_id,
            status="ready_to_run",
            error_code="worker_dispatch_failed",
            error_message=message,
        )
        post.add_event(
            task_id,
            "error",
            "worker_dispatch_failed",
            "算力端派发失败，任务已退回可执行队列",
            {"error": message},
        )
        return {"task_id": task_id, "status": "ready_to_run", "error": message, "task": task}

    def api_run_postprocess_task(self, task_id: str) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        status = str(task.get("status") or "")
        if status not in RUNNABLE_POSTPROCESS_STATUSES:
            return {"status": "skipped", "reason": "not_runnable", "task": task}
        settings_payload = post.get_settings()
        worker_status = self.compute.status() if postprocess_task_needs_worker(task, settings_payload) else {}
        if worker_status and not bool(worker_status.get("online") or worker_status.get("status") == "ok"):
            updated = record_worker_offline(
                post,
                task,
                worker_status,
                "算力端离线，单任务执行已保留在等待队列",
            )
            return {"status": "waiting_worker", "task": updated}
        claimed = self.claim_postprocess_task_for_dispatch(task)
        if not claimed:
            return {"status": "skipped", "reason": "status_changed", "task": post.get_task(task_id)}
        try:
            return self.dispatch_postprocess_task(claimed)
        except Exception as exc:
            return self.rollback_postprocess_dispatch(task_id, exc)

    def reset_postprocess_task_for_retry(self, task: dict[str, Any]) -> str:
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        input_path = str(task.get("input_path") or "").strip()
        torrent_hash = str(task.get("torrent_hash") or "").strip()
        if input_path:
            post.update_task(task_id, status="ready_to_run", error_code="", error_message="")
            return "ready_to_run"
        if torrent_hash:
            qb_row = post.get_qb_torrent(torrent_hash)
            qb_progress = float((qb_row or {}).get("progress") or 0)
            qb_status = "downloading" if qb_progress > 0 else "torrent_pushed"
            post.update_qb_torrent(torrent_hash, status=qb_status)
            post.update_task(task_id, status=qb_status, error_code="", error_message="")
            post.add_event(task_id, "info", "retry_waiting_qb", "任务缺少输入文件，已恢复 qB 轮询等待回写路径", {
                "torrent_hash": torrent_hash,
                "qb_status": qb_status,
                "qb_progress": qb_progress,
            })
            return qb_status
        post.update_task(task_id, status="ready_to_run", error_code="", error_message="")
        return "ready_to_run"

    def claim_postprocess_task_for_dispatch(self, task: dict[str, Any]) -> dict[str, Any] | None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return None
        claimed = self.services.postprocess().claim_task_status(task_id, RUNNABLE_POSTPROCESS_STATUSES, DISPATCHING_POSTPROCESS_STATUS)
        if claimed:
            self.services.postprocess().add_event(task_id, "info", "task_dispatch_claimed", "后处理任务已进入派发保护状态")
        return claimed

    def hold_postprocess_task_missing_input(self, task: dict[str, Any]) -> dict[str, Any] | None:
        if str(task.get("input_path") or "").strip():
            return None
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        torrent_hash = str(task.get("torrent_hash") or "").strip()
        if torrent_hash:
            next_status = self.reset_postprocess_task_for_retry(task)
            return {
                "task_id": task_id,
                "status": next_status,
                "reason": "missing_input_waiting_qb",
                "torrent_hash": torrent_hash,
            }
        message = "等待下载完成或路径回写，当前任务缺少输入文件"
        updated = post.update_task(task_id, status=MISSING_INPUT_POSTPROCESS_STATUS, error_code="", error_message=message)
        if updated:
            post.add_event(task_id, "warning", "missing_input_waiting", message)
        return {
            "task_id": task_id,
            "status": MISSING_INPUT_POSTPROCESS_STATUS,
            "reason": "missing_input_no_torrent",
        }

    def hold_postprocess_tasks_missing_input(self, tasks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        runnable: list[dict[str, Any]] = []
        held: list[dict[str, Any]] = []
        for task in tasks:
            held_item = self.hold_postprocess_task_missing_input(task)
            if not held_item:
                runnable.append(task)
                continue
            held.append(held_item)
        return runnable, held

    def run_selected_postprocess_tasks(self, task_ids: list[str]) -> dict[str, object]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        unique_ids = list(dict.fromkeys(str(item or "").strip() for item in task_ids if str(item or "").strip()))
        worker_status = self.compute.status()
        online = bool(worker_status.get("online") or worker_status.get("status") == "ok")
        recovered_finished = self.recover_finished_worker_jobs(worker_status) if online else []
        recovered_missing = self.recover_missing_worker_jobs(worker_status) if online else []
        tasks: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for task_id in unique_ids:
            task = post.get_task(task_id)
            if not task:
                skipped.append({"task_id": task_id, "reason": "not_found"})
                continue
            status = str(task.get("status") or "")
            if status not in RUNNABLE_POSTPROCESS_STATUSES:
                skipped.append({"task_id": task_id, "status": status, "reason": "not_runnable"})
                continue
            tasks.append(task)

        tasks, held_missing_input = self.hold_postprocess_tasks_missing_input(tasks)
        local_candidates = [task for task in tasks if not postprocess_task_needs_worker(task, settings_payload)]
        worker_candidates = [task for task in tasks if postprocess_task_needs_worker(task, settings_payload)]
        updated: list[dict[str, Any]] = []
        dispatch_failures: list[dict[str, Any]] = []
        for task in local_candidates:
            claimed = self.claim_postprocess_task_for_dispatch(task)
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                updated.append(self.dispatch_postprocess_task(claimed))
            except Exception as exc:
                message = str(exc)
                post.update_task(str(task["id"]), status="ready_to_run", error_code="local_postprocess_failed", error_message=message)
                post.add_event(str(task["id"]), "error", "local_postprocess_failed", "批量运行本地后处理失败，任务保留可重试", {"error": message})
                failure = {"task_id": task["id"], "status": "ready_to_run", "error": message}
                updated.append(failure)
                dispatch_failures.append(failure)

        if not online:
            for task in worker_candidates:
                record_worker_offline(
                    post,
                    task,
                    worker_status,
                    "算力端离线，批量运行已保留在等待队列",
                )
            return {
                "status": "waiting_worker" if worker_candidates else "dispatched",
                "selected": len(unique_ids),
                "runnable": len(tasks),
                "updated": len(updated) - len(dispatch_failures),
                "failed": len(dispatch_failures),
                "failures": dispatch_failures,
                "waiting": len(worker_candidates),
                "held": held_missing_input,
                "skipped": skipped,
                "recovered_finished": recovered_finished,
                "recovered_missing": recovered_missing,
                "worker_status": worker_status,
                "tasks": updated,
            }

        max_concurrency = effective_postprocess_worker_limit(settings_payload, worker_status)
        active_count = self.active_postprocess_worker_count()
        available_slots = max(0, max_concurrency - active_count)
        if available_slots <= 0:
            for task in worker_candidates:
                if task.get("status") == "waiting_worker":
                    post.update_task(str(task["id"]), status="ready_to_run", error_code="", error_message="")
                post.add_event(str(task["id"]), "info", "worker_concurrency_full", "后处理并发已满，选中任务保留在可执行队列", {
                    "max_concurrency": max_concurrency,
                    "active_count": active_count,
                })
            return {
                "status": "concurrency_full",
                "selected": len(unique_ids),
                "runnable": len(tasks),
                "updated": len(updated) - len(dispatch_failures),
                "failed": len(dispatch_failures),
                "failures": dispatch_failures,
                "queued": len(worker_candidates),
                "held": held_missing_input,
                "skipped": skipped,
                "recovered_finished": recovered_finished,
                "recovered_missing": recovered_missing,
                "max_concurrency": max_concurrency,
                "active_count": active_count,
                "worker_status": worker_status,
                "tasks": updated,
            }

        deferred = max(0, len(worker_candidates) - available_slots)
        for task in worker_candidates[:available_slots]:
            claimed = self.claim_postprocess_task_for_dispatch(task)
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                updated.append(self.dispatch_postprocess_task(claimed))
            except Exception as exc:
                failure = self.rollback_postprocess_dispatch(str(task["id"]), exc, "批量运行派发失败")
                updated.append(failure)
                dispatch_failures.append(failure)
        for task in worker_candidates[available_slots:]:
            if task.get("status") == "waiting_worker":
                post.update_task(str(task["id"]), status="ready_to_run", error_code="", error_message="")
            post.add_event(str(task["id"]), "info", "worker_concurrency_deferred", "后处理并发槽位不足，选中任务保留在可执行队列", {
                "max_concurrency": max_concurrency,
                "active_count": active_count,
                "available_slots": available_slots,
            })
        return {
            "status": "dispatch_failed" if dispatch_failures and len(dispatch_failures) == len(updated) else "partial" if dispatch_failures else "dispatched",
            "selected": len(unique_ids),
            "runnable": len(tasks),
            "updated": len(updated) - len(dispatch_failures),
            "failed": len(dispatch_failures),
            "failures": dispatch_failures,
            "deferred": deferred,
            "held": held_missing_input,
            "skipped": skipped,
            "recovered_finished": recovered_finished,
            "recovered_missing": recovered_missing,
            "max_concurrency": max_concurrency,
            "active_count": active_count,
            "worker_status": worker_status,
            "tasks": updated,
        }

    def run_postprocess_queue(self) -> dict[str, object]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        worker_status = self.compute.status()
        online = bool(worker_status.get("online") or worker_status.get("status") == "ok")
        recovered_finished = self.recover_finished_worker_jobs(worker_status) if online else []
        recovered_missing = self.recover_missing_worker_jobs(worker_status) if online else []
        candidates = post.list_tasks(statuses=["waiting_worker", "ready_to_run"], limit=500, order="asc")
        candidates, held_missing_input = self.hold_postprocess_tasks_missing_input(candidates)
        local_candidates = [task for task in candidates if not postprocess_task_needs_worker(task, settings_payload)]
        worker_candidates = [task for task in candidates if postprocess_task_needs_worker(task, settings_payload)]
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for task in local_candidates:
            claimed = self.claim_postprocess_task_for_dispatch(task)
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                updated.append(self.dispatch_postprocess_task(claimed))
            except Exception as exc:
                message = str(exc)
                post.update_task(task["id"], status="ready_to_run", error_code="local_postprocess_failed", error_message=message)
                post.add_event(task["id"], "error", "local_postprocess_failed", "本地后处理失败，任务保留可重试", {"error": message})
                updated.append({"task_id": task["id"], "status": "ready_to_run", "error": message})
        if not online:
            for task in worker_candidates:
                record_worker_offline(
                    post,
                    task,
                    worker_status,
                    "算力端离线，任务保留在等待队列",
                )
            return {
                "status": "waiting_worker" if worker_candidates else "dispatched",
                "updated": len(updated),
                "waiting": len(worker_candidates),
                "held": held_missing_input,
                "skipped": skipped,
                "recovered_finished": recovered_finished,
                "recovered_missing": recovered_missing,
                "worker_status": worker_status,
                "tasks": updated,
            }

        max_concurrency = effective_postprocess_worker_limit(settings_payload, worker_status)
        active_count = self.active_postprocess_worker_count()
        available_slots = max(0, max_concurrency - active_count)
        if available_slots <= 0:
            for task in worker_candidates:
                if task.get("status") == "waiting_worker":
                    post.update_task(task["id"], status="ready_to_run")
                post.add_event(task["id"], "info", "worker_concurrency_full", "后处理并发已满，任务保留在可执行队列", {
                    "max_concurrency": max_concurrency,
                    "active_count": active_count,
                })
            return {
                "status": "concurrency_full",
                "updated": len(updated),
                "queued": len(worker_candidates),
                "held": held_missing_input,
                "skipped": skipped,
                "recovered_finished": recovered_finished,
                "recovered_missing": recovered_missing,
                "max_concurrency": max_concurrency,
                "active_count": active_count,
                "worker_status": worker_status,
                "tasks": updated,
            }

        deferred = max(0, len(worker_candidates) - available_slots)
        for task in worker_candidates[:available_slots]:
            claimed = self.claim_postprocess_task_for_dispatch(task)
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                result = self.dispatch_postprocess_task(claimed)
                updated.append(result)
            except Exception as exc:
                updated.append(self.rollback_postprocess_dispatch(str(task["id"]), exc))
        for task in worker_candidates[available_slots:]:
            if task.get("status") == "waiting_worker":
                post.update_task(task["id"], status="ready_to_run")
            post.add_event(task["id"], "info", "worker_concurrency_deferred", "后处理并发槽位不足，任务保留在可执行队列", {
                "max_concurrency": max_concurrency,
                "active_count": active_count,
                "available_slots": available_slots,
            })
        return {
            "status": "dispatched",
            "updated": len(updated),
            "deferred": deferred,
            "held": held_missing_input,
            "skipped": skipped,
            "recovered_finished": recovered_finished,
            "recovered_missing": recovered_missing,
            "max_concurrency": max_concurrency,
            "active_count": active_count,
            "tasks": updated,
            "worker_status": worker_status,
        }
