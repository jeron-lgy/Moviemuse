"""Combine subtitle and postprocessing jobs for the paged task center."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from ...shared.jobs import job_payload
from ...shared.runtime import settings
from ...shared.subtitle_service import load_compute_config
from ..dependencies import ComputeGateway, ControllerServices
from ..postprocess_service import TERMINAL_TASK_STATUSES, automation_since, task_in_automation_window
from ..worker_results import cancel_review_attempt, transcode_attempt
from ..subtitle_cache import normalize_subtitle_job_items
from ..subscriptions import resident, stages
from . import task_groups
from .queue import RUNNABLE_POSTPROCESS_STATUSES
from .repairs import RETRYABLE_ERRORS, needs_recognition


TASK_CENTER_RUNNING_STATUS_KEYS = {"running", "translating"}
TASK_CENTER_WAITING_STATUS_KEYS = {"queued", "translation_queued"}


def task_center_postprocess_status_key(task: dict[str, Any]) -> str:
    if task.get("status") in {"paused", "archived"}:
        return task["status"]
    if task.get("automation_held"):
        return "paused"
    if task.get("standard_progress"):
        return task["standard_progress"]["status"]
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    if data.get("subtitle_repair_only") and task.get("status") == "subtitle_processing":
        return "translating"
    if task.get("status") == "ignored" and task.get("error_code") == "user_cancelled":
        return "cancelled"
    if task.get("status") == "ignored" and task.get("error_code") in {"queue_duplicate", "queue_existing"}:
        return "skipped"
    if task.get("status") == "cancel_pending":
        return "queued" if task.get("error_code") == "worker_cancel_review" else "running"
    if str(data.get("qb_state") or "") == "missingFiles":
        source_trash = data.get("source_trash") if isinstance(data.get("source_trash"), dict) else {}
        expected_missing = (
            str(task.get("status") or "") == "completed"
            or str(source_trash.get("status") or "") in {"moved", "skipped"}
            or bool(source_trash.get("target"))
            or bool(data.get("version_id"))
            or bool(data.get("activation"))
        )
        return "detached" if expected_missing else "failed"
    status = str(task.get("status") or "")
    if status in {"waiting_worker", "waiting_input", "ready_to_run", "created"}:
        return "queued"
    if status in {"dispatching", "sent_to_worker", "transcoding", "worker_done", "transcode_validating",
                  "version_validating", "jellyfin_refreshing", "mteam_searching"}:
        return "running"
    if status in {"subtitle_processing", "subtitle_validating", "transcode_done"}:
        return "translating"
    if status == "completed":
        return "completed"
    if status in {"failed", "ignored", "conflict", "expired"}:
        return "failed"
    return "queued"


def task_center_subtitle_status_key(job: dict[str, Any]) -> str:
    status = str(job.get("status") or "queued")
    if status == "translating" and "等待翻译字幕" in str(job.get("message") or ""):
        return "translation_queued"
    if status in TASK_CENTER_RUNNING_STATUS_KEYS | TASK_CENTER_WAITING_STATUS_KEYS | {"completed", "failed", "cancelled"}:
        return status
    return "queued"


def task_center_subtitle_job_time(job: dict[str, Any]) -> float:
    try:
        return float(job.get("updated_at") or job.get("finished_at") or job.get("created_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def task_center_subtitle_status_rank(job: dict[str, Any]) -> tuple[int, float]:
    # A successful older attempt must not hide the latest failure.
    active = task_center_subtitle_status_key(job) in TASK_CENTER_RUNNING_STATUS_KEYS | TASK_CENTER_WAITING_STATUS_KEYS
    return int(active), task_center_subtitle_job_time(job)


def coalesce_task_center_subtitle_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for job in jobs:
        path = str(job.get("video_path") or "").strip().replace("\\", "/").lower()
        key = path or f"id:{job.get('id') or ''}"
        current = grouped.get(key)
        if current is None or task_center_subtitle_status_rank(job) > task_center_subtitle_status_rank(current):
            grouped[key] = job
    return list(grouped.values())


def task_center_item(source_type: str, raw: dict[str, Any]) -> dict[str, Any]:
    status = raw.get("status")
    if source_type == "subtitle":
        status_key = task_center_subtitle_status_key(raw)
        sort_time = task_center_subtitle_job_time(raw)
        can_retry = status in {"failed", "completed"}
        active = status in {"queued", "running", "translating", "translation_queued"}
    else:
        status_key = task_center_postprocess_status_key(raw)
        active = status not in TERMINAL_TASK_STATUSES
        can_retry = not active and status_key != "skipped" and not raw.get("retry_blocked") and (
            status != "completed" or bool(RETRYABLE_ERRORS.intersection(str(raw.get("error_code") or "").split(";")))
        )
        try:
            sort_time = float(raw.get("updated_at") or raw.get("created_at") or 0)
        except (TypeError, ValueError):
            sort_time = 0.0
    if status_key in {"paused", "archived"}:
        can_retry = active = False
    standard = raw.get("standard_progress")
    if standard:
        sort_time = max(sort_time, standard["updated"])
        if standard["phase"] != "held":
            can_retry = False
    return {
        "source_type": source_type,
        "status_key": status_key,
        "can_run": (source_type == "postprocess" and not standard and status in RUNNABLE_POSTPROCESS_STATUSES
                    and not raw.get("dispatch_blocked") and not raw.get("automation_held") and not raw.get("batch_pending")),
        "can_retry": can_retry,
        "retry_recognition": source_type == "postprocess" and status == "completed" and can_retry and needs_recognition(raw),
        "can_cancel_transcode": source_type == "postprocess" and status in {
            "dispatching", "sent_to_worker", "transcoding", "cancel_pending"
        } and bool(transcode_attempt(raw)),
        "cancel_review_job_id": cancel_review_attempt(raw) if source_type == "postprocess" else "",
        "cancel_before_delete": active,
        "sort_time": sort_time,
        "raw": raw,
    }


@dataclass(frozen=True)
class TaskCenter:
    services: ControllerServices
    compute: ComputeGateway

    def postprocess_page_payload(self) -> dict[str, Any]:
        post = self.services.postprocess()
        tasks = post.list_tasks(limit=200)
        qb_rows = {row["task_id"]: row for row in post.list_qb_torrents(limit=500)}
        settings_payload = post.get_settings()
        worker_status = self.compute.status()
        _, _, data_dir = settings()
        compute_config = load_compute_config(data_dir)
        waiting_count = sum(1 for task in tasks if task.get("status") == "waiting_worker")
        ready_count = sum(1 for task in tasks if task.get("status") == "ready_to_run")
        transcode_running_statuses = {
            "sent_to_worker",
            "transcoding",
            "worker_done",
            "transcode_validating",
            "subtitle_processing",
            "subtitle_validating",
            "downloading",
        }
        transcode_waiting_statuses = {"waiting_worker", "ready_to_run", "created"}
        return {
            "tasks": tasks,
            "qb_torrents": qb_rows,
            "postprocess_settings": settings_payload,
            "compute_config": compute_config,
            "worker_status": worker_status,
            "waiting_count": waiting_count,
            "ready_count": ready_count,
            "transcode_waiting_count": sum(1 for task in tasks if str(task.get("status") or "") in transcode_waiting_statuses),
            "transcode_running_count": sum(1 for task in tasks if str(task.get("status") or "") in transcode_running_statuses),
            "transcode_failed_count": sum(task_center_postprocess_status_key(task) == "failed" for task in tasks),
            "transcode_completed_count": sum(1 for task in tasks if str(task.get("status") or "") == "completed"),
        }

    def api_task_decision(self, payload: dict):
        return task_groups.batch_decision(self, payload)

    def api_task_center(
        self,
        scope: str = "current",
        category: str = "all",
        page: int = 1,
        page_size: int = 20,
        origin: str = "all",
        selection: bool = False,
        focus: str = "",
    ) -> dict[str, object]:
        safe_page_size = max(1, min(100, int(page_size or 20)))

        post = self.services.postprocess()
        blocked = post.dispatch_conflicts(include_retries=True)
        policy = post.get_settings()
        since = automation_since(policy)
        tasks = post.list_tasks(limit=None)
        linked_subtitles = stages.attach(tasks, resident.jobs())
        for task in tasks:
            if (task.get("data") or {}).get("batch_run_at") and task["data"]["batch_run_at"] == task["updated_at"]:
                task["batch_pending"] = True
            if not task_in_automation_window(task, since):
                if task["status"] not in TERMINAL_TASK_STATUSES:
                    task["automation_held"] = True
                elif task["status"] != "completed":
                    task["retry_blocked"] = True
                    task["before_automation_start"] = True
            if task["id"] not in blocked:
                continue
            if task["status"] in RUNNABLE_POSTPROCESS_STATUSES:
                task["dispatch_blocked"] = True
            elif task["status"] in TERMINAL_TASK_STATUSES:
                task["retry_blocked"] = True
        verified = post.history_audits()
        for task in tasks:
            receipt = verified.get(task.get("av_id"))
            if (not task.get("standard_progress") and receipt and receipt.get("code") == "ok"
                    and receipt.get("playable") and task.get("output_path")
                    and task["output_path"] in (receipt.get("path"), (receipt.get("product") or {}).get("path"))):
                task["library_verified"] = True
        if self.compute.backend_url():
            subtitle_payload = self.compute.subtitle_jobs(limit=0)
            subtitle_jobs = normalize_subtitle_job_items(subtitle_payload.get("jobs"))
        else:
            subtitle_jobs = [job_payload(job) for job in self.compute.subtitles().list_jobs()]
        # Collapse only a unique explicit parent. A shared number or path is insufficient.
        parents = {}
        for task in tasks:
            sub_id = (task.get("data") or {}).get("subtitle_job_id")
            if sub_id and not task.get("standard_progress"):
                parents[sub_id] = None if sub_id in parents else task
        for sub in subtitle_jobs:
            parent = parents.get(sub.get("id"))
            if parent is not None:
                parent["linked_subtitle"] = {k: sub.get(k) for k in ("id", "status", "partial_success", "updated_at")}
                linked_subtitles.add(sub["id"])
        postprocess_items = [task_center_item("postprocess", task) for task in tasks]
        subtitle_items = [
            task_center_item("subtitle", job)
            for job in (subtitle_jobs if focus.startswith("subtitle:") else coalesce_task_center_subtitle_jobs(subtitle_jobs))
            if job.get("id") not in linked_subtitles
        ]
        all_items = sorted(postprocess_items + subtitle_items, key=lambda item: float(item["sort_time"]), reverse=True)

        if focus:
            # A task may finish or change group between following a link and loading the page.
            all_items = task_groups.focused(all_items, focus)
        filtered, counts, origins = task_groups.group_items(all_items, scope, category, origin, across=bool(focus))
        if selection:
            return {"selection": [task_groups.selection_item(item) for item in filtered]}
        total = len(filtered)
        page_count = max(1, (total + safe_page_size - 1) // safe_page_size)
        safe_page = max(1, min(page_count, int(page or 1)))
        start = (safe_page - 1) * safe_page_size
        return {
            "items": [dict(item, snapshot=task_groups.selection_item(item))
                      for item in filtered[start : start + safe_page_size]],
            "origins": origins,
            "counts": counts,
            "pagination": {
                "page": safe_page,
                "page_size": safe_page_size,
                "page_count": page_count,
                "total": total,
                "start": start + 1 if total else 0,
                "end": min(start + safe_page_size, total),
            },
            "settings": policy,
            "worker_status": self.compute.status(),
        }
