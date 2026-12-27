"""Claim tasks, enforce concurrency limits and roll back failed dispatches."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from fastapi import HTTPException

from ...shared.compute_protocol import incompatibility
from ...shared.transcode_output import file_identity
from ..dependencies import ComputeGateway, ControllerServices
from ..postprocess_service import WorkerCapacityFull, automation_since, queue_resume_time, task_in_automation_window
from ..worker_results import track_local_step, worker_accepting
from .dispatch import record_worker_offline


def worker_wait_reason(status: dict[str, Any]) -> str:
    if incompatibility(status):
        return "worker_incompatible"
    return "worker_paused" if status.get("compute_enabled") is False else "worker_offline"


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


def can_overlap_subtitles(settings: dict[str, Any], status: dict[str, Any]) -> bool:
    if not (settings.get("worker_auto_run") and settings.get("auto_transcode_enabled")
            and settings.get("auto_subtitle_enabled") and int(settings.get("max_concurrency") or 1) >= 2):
        return False
    config = status.get("effective_config") if isinstance(status, dict) else None
    limits = config.get("safe_limits") if isinstance(config, dict) else None
    return isinstance(limits, dict) and all(
        type(limits.get(name)) is int and limits[name] >= 2 for name in ("transcode", "subtitle")
    )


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

    def _dispatch(self, task: dict[str, Any]) -> dict[str, Any]:
        with track_local_step(task["id"]):
            return self.dispatch_postprocess_task(task)

    def resume_downloaded_task(self, task_id: str, *, overlap_subtitles: bool = False) -> dict[str, Any]:
        """Resume an already downloaded job in place, retaining the qB binding and input."""
        post = self.services.postprocess()
        task = post.get_task(task_id)
        since = automation_since(post.get_settings())
        if (not task or task["status"] not in RUNNABLE_POSTPROCESS_STATUSES
                or task_in_automation_window(task, since)
                or task["task_type"] not in {"subscription", "external_qb"}
                or task.get("supersede_version_id") or task.get("output_path")):
            raise ValueError("仅可恢复已暂停且尚未开始处理的下载任务")
        if task_id in post.dispatch_conflicts() or post.active_version(task["av_id"]) or post.review_products(task_id):
            raise ValueError("请先核对同号任务或已有成品")
        torrent = post.get_qb_torrent(task["torrent_hash"])
        ready = task["data"].get("file_ready") or {}
        if (not torrent or torrent["task_id"] != task_id or torrent["status"] != "downloaded"
                or torrent["progress"] < 1 or not ready.get("ok") or ready.get("path") != task["input_path"]):
            raise ValueError("下载记录与待处理文件不匹配")
        source = file_identity(Path(task["input_path"]))
        if source["size"] != ready.get("file_size"):
            raise ValueError("源文件大小已经改变")
        now = time.time()
        if now < since:
            raise ValueError("尚未到达自动处理起始时间")
        updated = post.update_task(
            task_id, expected_status=task["status"], expected_updated_at=task["updated_at"],
            status="ready_to_run", error_code="", error_message="",
            data={"queue_resumed_at": now, "resume_input": source, "queue_overlap_subtitles": overlap_subtitles},
        )
        if not updated:
            raise ValueError("任务已变化，请刷新后核对")
        post.add_event(task_id, "info", "queue_resumed", "旧任务已恢复，保留原下载和配套文件")
        return updated

    def rollback_postprocess_dispatch(
        self, claimed: dict[str, Any], exc: Exception, message_prefix: str = "算力端派发失败", *, local: bool = False,
    ) -> dict[str, object]:
        post = self.services.postprocess()
        task_id = claimed["id"]
        current = post.get_task(task_id)
        if (not current or current["status"] not in {"dispatching", "sent_to_worker", "version_validating"}
                or current["data"].get("dispatch_attempt") != claimed["data"].get("dispatch_attempt")):
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        message = f"{message_prefix}: {detail}" if detail else message_prefix
        code = "local_postprocess_failed" if local else "worker_dispatch_failed"
        task = post.update_task(
            task_id,
            expected_status=current["status"],
            expected_updated_at=current["updated_at"],
            status="ready_to_run",
            error_code=code,
            error_message=message,
        )
        if not task:
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
        post.add_event(
            task_id,
            "error",
            code,
            f"{message_prefix}，任务已退回可执行队列",
            {"error": message},
        )
        return {"task_id": task_id, "status": "ready_to_run", "error": message, "task": task}

    def api_run_postprocess_task(self, task_id: str, *, expected_version=None) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if expected_version is not None and task.get("updated_at") != expected_version:
            return {"status": "skipped", "reason": "status_changed"}
        status = str(task.get("status") or "")
        if status not in RUNNABLE_POSTPROCESS_STATUSES:
            return {"status": "skipped", "reason": "not_runnable", "task": task}
        settings_payload = post.get_settings()
        if not task_in_automation_window(task, automation_since(settings_payload)):
            return {"status": "skipped", "reason": "before_automation_start", "task": task}
        if task_id in post.dispatch_conflicts():
            return {"status": "skipped", "reason": "same_av_conflict", "task": task}
        needs_worker = postprocess_task_needs_worker(task, settings_payload)
        worker_status = self.compute.status() if needs_worker else {}
        if needs_worker and not worker_accepting(worker_status):
            updated = record_worker_offline(
                post,
                task,
                worker_status,
                "算力端离线，单任务执行已保留在等待队列",
            )
            if not updated:
                return {"status": "skipped", "reason": "status_changed"}
            reason = worker_wait_reason(worker_status)
            return {"status": "waiting_worker", "reason": reason, "task": updated}
        held = self.hold_postprocess_task_missing_input(task)
        if held:
            return held
        limit = effective_postprocess_worker_limit(settings_payload, worker_status) if needs_worker else None
        try:
            claimed = self.claim_postprocess_task_for_dispatch(task, limit)
        except WorkerCapacityFull:
            return self.defer_task(task)
        if not claimed:
            return {"status": "skipped", "reason": "status_changed", "task": post.get_task(task_id)}
        try:
            return self._dispatch(claimed)
        except Exception as exc:
            return self.rollback_postprocess_dispatch(claimed, exc)

    def reset_postprocess_task_for_retry(self, task: dict[str, Any]) -> str | None:
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        input_path = str(task.get("input_path") or "").strip()
        torrent_hash = str(task.get("torrent_hash") or "").strip()
        if not input_path and torrent_hash:
            qb_row = post.get_qb_torrent(torrent_hash)
            qb_progress = float((qb_row or {}).get("progress") or 0)
            qb_status = "downloading" if qb_progress > 0 else "torrent_pushed"
            if not post.claim_task_status(task_id, {task["status"]}, qb_status):
                return None
            post.update_qb_torrent(torrent_hash, status=qb_status)
            post.add_event(task_id, "info", "retry_waiting_qb", "任务缺少输入文件，已恢复 qB 轮询等待回写路径", {
                "torrent_hash": torrent_hash,
                "qb_status": qb_status,
                "qb_progress": qb_progress,
            })
            return qb_status
        if not post.claim_task_status(task_id, {task["status"]}, "ready_to_run"):
            return None
        return "ready_to_run"

    def _still_queued(self, task: dict[str, Any]) -> bool:
        post = self.services.postprocess()
        if task["status"] == "waiting_worker":
            return bool(post.claim_task_status(task["id"], {"waiting_worker"}, "ready_to_run"))
        current = post.get_task(task["id"])
        return bool(current and current["status"] == "ready_to_run" and current["updated_at"] == task["updated_at"])

    def defer_task(self, task: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        task_id = task["id"]
        if not self._still_queued(task):
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
        post.add_event_if_due(task_id, "info", "worker_concurrency_full", "算力端并发已满，任务保留在队列",
                              min_interval_seconds=300)
        return {"task_id": task_id, "status": "ready_to_run", "reason": "concurrency_full"}

    def claim_postprocess_task_for_dispatch(self, task: dict[str, Any], worker_limit: int | None, *,
                                            overlap_subtitles: bool = False) -> dict[str, Any] | None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return None
        if task.get("status") not in RUNNABLE_POSTPROCESS_STATUSES:
            return None
        # Keep the original receipt when only the subtitle stage remains.
        attempt = {"dispatch_attempt": uuid4().hex}
        if not (task.get("data") or {}).get("pending_subtitle_for"):
            attempt.update({
                "worker_job_id": "", "worker_result": {}, "worker_done": {}, "worker_payload": {},
                "worker_sync": {}, "subtitle_job_id": "", "subtitle_status": {}, "worker_id": "",
                "worker_endpoint": "", "worker_protocol": None, "source_identity": {},
                "subtitle_worker_id": "", "subtitle_worker_endpoint": "",
            })
        claimed = self.services.postprocess().update_task(
            task_id, expected_status=task["status"], expected_updated_at=task.get("updated_at"),
            guard_dispatch=True, worker_limit=worker_limit, overlap_subtitles=overlap_subtitles,
            status=DISPATCHING_POSTPROCESS_STATUS if worker_limit else "version_validating",
            error_code="", error_message="", data=attempt,
        )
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
            if not next_status:
                return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
            return {
                "task_id": task_id,
                "status": next_status,
                "reason": "missing_input_waiting_qb",
                "torrent_hash": torrent_hash,
            }
        message = "等待下载完成或路径回写，当前任务缺少输入文件"
        updated = post.update_task(task_id, expected_status=task["status"], status=MISSING_INPUT_POSTPROCESS_STATUS, error_code="", error_message=message)
        if not updated:
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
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

    def filter_dispatch_conflicts(
        self, tasks: list[dict[str, Any]], skipped: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        blocked = self.services.postprocess().dispatch_conflicts()
        for task in tasks:
            if task["id"] in blocked:
                skipped.append({"task_id": task["id"], "reason": "same_av_conflict"})
        return [task for task in tasks if task["id"] not in blocked]

    def run_selected_postprocess_tasks(self, task_ids: list[str]) -> dict[str, object]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        since = automation_since(settings_payload)
        unique_ids = list(dict.fromkeys(str(item or "").strip() for item in task_ids if str(item or "").strip()))
        worker_status = self.compute.status()
        online = worker_accepting(worker_status)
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
            if not task_in_automation_window(task, since):
                skipped.append({"task_id": task_id, "status": status, "reason": "before_automation_start"})
                continue
            tasks.append(task)

        tasks = self.filter_dispatch_conflicts(tasks, skipped)
        tasks, held_missing_input = self.hold_postprocess_tasks_missing_input(tasks)
        skipped.extend(item for item in held_missing_input if item["status"] == "skipped")
        held_missing_input = [item for item in held_missing_input if item["status"] != "skipped"]
        local_candidates = [task for task in tasks if not postprocess_task_needs_worker(task, settings_payload)]
        worker_candidates = [task for task in tasks if postprocess_task_needs_worker(task, settings_payload)]
        updated: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []

        def dispatch(task: dict[str, Any], *, local: bool) -> None:
            task_id = task["id"]
            try:
                claimed = self.claim_postprocess_task_for_dispatch(task, None if local else limit)
            except WorkerCapacityFull:
                item = self.defer_task(task)
                (skipped if item["status"] == "skipped" else pending).append(item)
                return
            if not claimed:
                skipped.append({"task_id": task_id, "reason": "status_changed"})
                return
            try:
                result = {**self._dispatch(claimed), "task_id": task_id}
            except Exception as exc:
                prefix = "批量运行本地后处理失败" if local else "批量运行派发失败"
                result = self.rollback_postprocess_dispatch(claimed, exc, prefix, local=local)
            # Local validation and activation can fail without raising an exception.
            if result.get("reason") == "worker_ack_pending":
                pending.append(result)
                return
            if result.get("status") in {"skipped", "ignored"}:
                skipped.append(result)
                return
            if result.get("error") or result.get("status") not in {"completed", "sent_to_worker", "subtitle_processing"}:
                result["error"] = (result.get("error") or result.get("message")
                                   or (result.get("validation") or {}).get("reason") or "后处理执行失败")
                failures.append(result)
            updated.append(result)

        for task in local_candidates:
            dispatch(task, local=True)

        extra: dict[str, Any] = {}
        if not online:
            for task in worker_candidates:
                if not record_worker_offline(post, task, worker_status, "算力端离线，批量运行已保留在等待队列"):
                    skipped.append({"task_id": task["id"], "reason": "status_changed"})
                    continue
                reason = worker_wait_reason(worker_status)
                pending.append({"task_id": task["id"], "status": "waiting_worker", "reason": reason})
            extra["waiting"] = len(pending)
            status = "waiting_worker" if pending else "dispatched"
        else:
            limit = effective_postprocess_worker_limit(settings_payload, worker_status)
            active = self.active_postprocess_worker_count()
            slots = max(0, limit - active)
            for task in worker_candidates[:slots]:
                dispatch(task, local=False)
            for task in worker_candidates[slots:]:
                task_id = task["id"]
                if not self._still_queued(task):
                    skipped.append({"task_id": task_id, "reason": "status_changed"})
                    continue
                stage = "worker_concurrency_deferred" if slots else "worker_concurrency_full"
                post.add_event(task_id, "info", stage, "后处理并发槽位不足，选中任务保留在可执行队列", {
                    "max_concurrency": limit, "active_count": active, "available_slots": slots,
                })
                pending.append({"task_id": task_id, "status": "ready_to_run", "reason": "concurrency_full"})
            extra.update(max_concurrency=limit, active_count=active)
            extra["deferred" if slots else "queued"] = sum(item["reason"] == "concurrency_full" for item in pending)
            extra["unconfirmed"] = sum(item["reason"] == "worker_ack_pending" for item in pending)
            status = "concurrency_full" if pending and not slots else "dispatched"

        if failures:
            status = "dispatch_failed" if len(failures) == len(updated) else "partial"
        # Keep the original aggregate fields and return one compact result per distinct ID.
        results = {}
        for outcome, group in (("skipped", skipped), ("waiting", held_missing_input + pending), ("accepted", updated)):
            for item in group:
                results[item["task_id"]] = {
                    "outcome": "failed" if item.get("error") else outcome,
                    **{key: item[key] for key in ("task_id", "status", "reason", "error") if key in item},
                }
        return {
            "status": status,
            "selected": len(unique_ids),
            "runnable": len(tasks),
            "updated": len(updated) - len(failures),
            "failed": len(failures),
            "failures": failures,
            "held": held_missing_input,
            "skipped": skipped,
            "results": [results[task_id] for task_id in unique_ids],
            "recovered_finished": recovered_finished,
            "recovered_missing": recovered_missing,
            "worker_status": worker_status,
            "tasks": updated,
            **extra,
        }

    def run_postprocess_queue(self) -> dict[str, object]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        worker_status = self.compute.status()
        online = worker_accepting(worker_status)
        recovered_finished = self.recover_finished_worker_jobs(worker_status) if online else []
        recovered_missing = self.recover_missing_worker_jobs(worker_status) if online else []
        skipped: list[dict[str, Any]] = []
        candidates = post.list_tasks(statuses=["waiting_worker", "ready_to_run"], limit=None,
                                     order="asc", automatic_only=True)
        # New downloads take the next free slot before a resumed backlog.
        candidates.sort(key=queue_resume_time)
        candidates = self.filter_dispatch_conflicts(candidates, skipped)
        candidates, held_missing_input = self.hold_postprocess_tasks_missing_input(candidates)
        local_candidates = [task for task in candidates if not postprocess_task_needs_worker(task, settings_payload)]
        worker_candidates = [task for task in candidates if postprocess_task_needs_worker(task, settings_payload)]
        updated: list[dict[str, Any]] = []
        for task in local_candidates:
            claimed = self.claim_postprocess_task_for_dispatch(task, None)
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                updated.append(self._dispatch(claimed))
            except Exception as exc:
                updated.append(self.rollback_postprocess_dispatch(claimed, exc, "本地后处理失败", local=True))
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
        overlap = (active_count <= max_concurrency and len(worker_candidates) > available_slots
                   and not (worker_candidates[available_slots].get("data") or {}).get("queue_subtitle_target")
                   and not (worker_candidates[available_slots].get("data") or {}).get("pending_subtitle_for")
                   and can_overlap_subtitles(settings_payload, worker_status) and post.has_resumed_subtitle())
        if overlap:
            available_slots += 1
        if available_slots <= 0:
            queued = 0
            for task in worker_candidates:
                if queue_resume_time(task):
                    # A mass resume already recorded a queue event. Avoid writing
                    # another event per waiting task on every full poll.
                    queued += 1
                    continue
                if not self._still_queued(task):
                    skipped.append({"task_id": task["id"], "reason": "status_changed"})
                    continue
                queued += 1
                post.add_event(task["id"], "info", "worker_concurrency_full", "后处理并发已满，任务保留在可执行队列", {
                    "max_concurrency": max_concurrency,
                    "active_count": active_count,
                })
            return {
                "status": "concurrency_full",
                "updated": len(updated),
                "queued": queued,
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
            try:
                claimed = self.claim_postprocess_task_for_dispatch(task, max_concurrency, overlap_subtitles=overlap)
            except WorkerCapacityFull:
                item = self.defer_task(task)
                if item["status"] == "skipped":
                    skipped.append(item)
                else:
                    deferred += 1
                continue
            if not claimed:
                skipped.append({"task_id": str(task.get("id") or ""), "reason": "status_changed"})
                continue
            try:
                result = self._dispatch(claimed)
                updated.append(result)
            except Exception as exc:
                updated.append(self.rollback_postprocess_dispatch(claimed, exc))
        for task in worker_candidates[available_slots:]:
            if queue_resume_time(task):
                continue
            if not self._still_queued(task):
                skipped.append({"task_id": task["id"], "reason": "status_changed"})
                deferred -= 1
                continue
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
