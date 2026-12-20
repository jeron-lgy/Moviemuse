"""Match Worker results to controller tasks and handle local transcode completion."""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from fastapi import HTTPException

from ..shared.transcode import cancel_transcode_job, transcode_inventory
from .dependencies import ComputeGateway
from .path_mapping import rewrite_backend_path_to_console
from .postprocess_service import PostprocessService, TERMINAL_TASK_STATUSES
from .postprocessing.repairs import repair_in_progress


WorkerSnapshot = tuple[list[dict[str, Any]], bool]
POSTPROCESS_TERMINAL_STATUSES = TERMINAL_TASK_STATUSES
VALIDATION_STATES = {"worker_done", "transcode_validating", "transcode_done", "version_validating",
                     "subtitle_validating", "jellyfin_refreshing"}
_steps: Counter[str] = Counter()
_steps_lock = threading.Lock()


@contextmanager
def track_local_step(task_id: str) -> Iterator[None]:
    """Keep a long but live copy/validation out of interrupted-task recovery."""
    with _steps_lock:
        _steps[task_id] += 1
    try:
        yield
    finally:
        with _steps_lock:
            _steps[task_id] -= 1
            if not _steps[task_id]:
                del _steps[task_id]


def local_step_active(task_id: str) -> bool:
    with _steps_lock:
        return bool(_steps[task_id])


def task_version_active(post: PostprocessService, task: dict[str, Any]) -> bool:
    active = post.active_version(task["av_id"])
    return bool(active and (active["id"] == task["data"].get("version_id")
                            or (active.get("metadata") or {}).get("task_id") == task["id"]))


def guarded_activation(post: PostprocessService, activate: Callable[..., Any], task_id: str, **kwargs: Any) -> dict[str, Any]:
    """End only the failing attempt. An already activated version must not be replayed."""
    with track_local_step(task_id):
        before = post.get_task(task_id)
        if not before:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if before["status"] in {"ignored", "cancel_pending"}:
            return {"status": "ignored", "reason": "status_changed"}
        try:
            return activate(task_id, **kwargs)
        except Exception as exc:
            current = post.get_task(task_id)
            if not current or current["status"] not in VALIDATION_STATES:
                if current and current["status"] in TERMINAL_TASK_STATUSES:
                    return {"status": current["status"], "message": current["error_message"]}
                raise
            if any(current["data"].get(key) != before["data"].get(key)
                   for key in ("dispatch_attempt", "worker_job_id", "subtitle_job_id")):
                return {"status": "ignored", "reason": "status_changed"}
            activated = task_version_active(post, current)
            state = "completed" if activated else "failed"
            code = "recovery_check_required" if activated else "activation_interrupted"
            detail = str(getattr(exc, "detail", exc)) or type(exc).__name__
            message = ("版本已激活，后续处理异常，请核对媒体库：" if activated else "成品校验或入库异常：") + detail
            updated = post.update_task(task_id, expected_status=current["status"], expected_updated_at=current["updated_at"],
                                       status=state, error_code=code, error_message=message)
            if not updated:
                return {"status": "ignored", "reason": "status_changed"}
            post.add_event(task_id, "warning" if activated else "error", code, message, {"stage": current["status"]})
            return {"status": state, "message": message}


def worker_online(status: dict[str, Any]) -> bool:
    return bool(status.get("online", status.get("status") == "ok")) and not status.get("pairing_required")


def worker_accepting(status: dict[str, Any]) -> bool:
    return worker_online(status) and status.get("compute_enabled") is not False


def postprocess_task_is_terminal(task: dict[str, Any] | None) -> bool:
    return str((task or {}).get("status") or "") in POSTPROCESS_TERMINAL_STATUSES


def worker_transcode_job_ids(worker_status: dict[str, Any]) -> set[str]:
    transcode_jobs_info = worker_status.get("transcode_jobs") if isinstance(worker_status, dict) else {}
    items = transcode_jobs_info.get("items", []) if isinstance(transcode_jobs_info, dict) else []
    ids: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("id"):
            ids.add(str(item.get("id")))
        if item.get("task_id"):
            ids.add(str(item.get("task_id")))
    return ids


def transcode_attempt(task: dict[str, Any]) -> str:
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    worker_result = data.get("worker_result") if isinstance(data.get("worker_result"), dict) else {}
    return str(data.get("worker_job_id") or worker_result.get("job_id") or "")


def _inventory(info: dict[str, Any], field: str) -> WorkerSnapshot:
    items = info.get(field)
    total = info.get("total")
    live = info.get("process_job_ids", [])
    if not isinstance(items, list) or not isinstance(live, list) or not all(isinstance(key, str) for key in live):
        return [], False
    jobs = [item for item in items if isinstance(item, dict)]
    ids = {str(job.get("id") or job.get("job_id") or "") for job in jobs}
    active = {str(job.get("id") or job.get("job_id") or "") for job in jobs
              if job.get("status") in {"queued", "running", "transcoding", "cancelling"}}
    storage = info.get("storage") or {}
    readable = isinstance(storage, dict) and storage.get("status") != "unavailable" and not storage.get("write_failed")
    complete = (readable and type(total) is int and total == len(items) == len(ids) and "" not in ids
                and set(live) <= active and info.get("active", len(active)) == len(active))
    # A known process takes precedence over a missing or stale terminal receipt.
    if not set(live) <= active:
        jobs = [job for job in jobs if (job.get("id") or job.get("job_id")) not in live]
        jobs.extend({"id": key, "status": "running"} for key in live)
    return jobs, complete


def worker_snapshot(compute: ComputeGateway, status: dict[str, Any]) -> WorkerSnapshot:
    info = status.get("transcode_jobs")
    partial, complete = _inventory(info, "items") if isinstance(info, dict) else ([], False)
    if complete:
        return partial, True
    if not compute.backend_url():
        return _inventory(transcode_inventory(), "jobs")
    payload, error = compute.get_safe("/api/transcode/jobs?limit=0")
    if not error and isinstance(payload, dict):
        jobs, complete = _inventory(payload, "jobs")
        # Absence in a second response cannot erase positive evidence from this poll.
        returned = {job.get("id") or job.get("job_id") for job in jobs}
        if complete and all((job.get("id") or job.get("job_id")) in returned for job in partial):
            return jobs, True
    return partial, False


def same_execution_mode(task: dict[str, Any], compute: ComputeGateway) -> bool:
    remote = bool(compute.backend_url())
    return task["data"].get("worker_remote", remote) == remote


def finish_task_stop(post: PostprocessService, task: dict[str, Any], source: str) -> dict[str, Any]:
    target = task["data"]["cancel_request"]
    updated = post.update_task(
        task["id"], expected_status="cancel_pending", expected_updated_at=task["updated_at"],
        status=target["status"], error_code=target["error_code"], error_message=target["error_message"],
        data={"worker_cancel_confirmed": source != "manual", "cancel_confirmation": source, "worker_sync": {}},
    )
    if not updated:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    message = "用户已核对转码进程并确认停止" if source == "manual" else "已确认算力端转码停止"
    post.add_event(task["id"], "info", "worker_cancel_confirmed", message,
                   {"worker_job_id": transcode_attempt(task), "source": source})
    return updated


def cancel_review_attempt(task: dict[str, Any]) -> str:
    if task.get("status") != "cancel_pending":
        return ""
    observation = task["data"].get("worker_sync") or {}
    attempt = transcode_attempt(task)
    if not attempt or observation.get("attempt") != attempt:
        return ""
    if observation.get("state") == "cancel_review":
        return attempt
    if observation.get("state") == "cancel_unconfirmed" and observation.get("complete"):
        since = worker_numeric_value(observation.get("since"), time.time())
        if time.time() - since >= _cancel_grace():
            return attempt
    return ""


def _cancel_grace() -> int:
    return max(10, int(os.getenv("POSTPROCESS_CANCEL_MISSING_GRACE_SECONDS", "60")))


def observe_unconfirmed_stop(post: PostprocessService, task: dict[str, Any], *,
                             snapshot: WorkerSnapshot | None = None, missing_endpoint: bool = False) -> dict[str, Any]:
    """Release only the scheduling slot after repeated absence. Keep deletion/retry locked."""
    attempt = transcode_attempt(task)
    jobs, complete = snapshot if snapshot is not None else ([], False)
    matching = [job for job in jobs if (job.get("id") or job.get("job_id")) == attempt]
    if complete and len(matching) == 1 and matching[0].get("task_id") == task["id"]:
        if matching[0].get("status") in {"worker_done", "failed", "cancelled"}:
            return finish_task_stop(post, task, "receipt")
    previous = task["data"].get("worker_sync") or {}
    reviewing = task["error_code"] == "worker_cancel_review"
    now = time.time()
    grace = _cancel_grace()
    if matching:
        state = "cancel_present"
        message = "算力端仍有本次任务，等待确认停止"
        reviewing = False
    elif reviewing:
        return task
    elif complete and missing_endpoint and attempt:
        state = "cancel_missing"
        message = "算力端未找到本次转码，等待再次核对"
        if (previous.get("state") == state and previous.get("attempt") == attempt
                and now - worker_numeric_value(previous.get("since"), now) >= grace):
            reviewing = True
            state = "cancel_review"
            message = "多次核对均未找到本次转码，已释放名额。请核对接收端进程后确认停止，记录仍保留"
    else:
        state = "cancel_unconfirmed"
        message = "无法核实转码是否停止，保留名额等待重试"
    if (previous.get("state") == state and previous.get("attempt") == attempt
            and previous.get("complete") == complete):
        return task
    code = "worker_cancel_review" if reviewing else "worker_cancel_pending"
    updated = post.update_task(
        task["id"], expected_status="cancel_pending", expected_updated_at=task["updated_at"],
        error_code=code, error_message=message,
        data={"worker_sync": {"state": state, "message": message, "attempt": attempt, "since": now, "complete": complete}},
    )
    if not updated:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    post.add_event(task["id"], "warning", state, message, {"worker_job_id": attempt})
    return updated


def request_task_stop(
    post: PostprocessService, compute: ComputeGateway, task: dict[str, Any], *,
    final_status: str = "ignored", code: str = "user_cancelled", message: str = "用户手动取消",
    snapshot: WorkerSnapshot | None = None,
) -> dict[str, Any]:
    """Reserve the attempt before contacting the worker. Never hold a DB lock during I/O."""
    task_id = task["id"]
    attempt = transcode_attempt(task)
    if task["status"] != "cancel_pending":
        stop_encoder = attempt and task["status"] in {"dispatching", "sent_to_worker", "transcoding"}
        target = {"status": final_status, "error_code": code, "error_message": message}
        fields = target
        if stop_encoder:
            fields = {"status": "cancel_pending", "error_code": "worker_cancel_pending",
                      "error_message": "等待算力端确认转码已停止，暂时保留任务记录",
                      "data": {"cancel_request": target, "worker_sync": {}, "worker_cancel_confirmed": False}}
        updated = post.update_task(task_id, expected_status=task["status"], expected_updated_at=task["updated_at"], **fields)
        if not updated:
            raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
        if not stop_encoder:
            return updated
        task = updated
        post.add_event(task_id, "info", "worker_cancel_pending", "已请求终止转码", {"worker_job_id": attempt})
    try:
        if task["data"].get("worker_remote", bool(compute.backend_url())):
            result = compute.post(f"/api/transcode/jobs/{attempt}/cancel", {"task_id": task_id}, timeout=10)
        else:
            result = cancel_transcode_job(attempt, task_id)
        if (result.get("task_id") != task_id or result.get("job_id") != attempt
                or result.get("status") not in {"cancelled", "failed", "worker_done"}):
            raise ValueError("未收到本次转码任务的终止确认")
    except Exception as exc:
        post.add_event_if_due(task_id, "warning", "worker_cancel_unconfirmed", "算力端尚未确认终止，稍后重试",
                              {"worker_job_id": attempt, "error": str(exc)}, min_interval_seconds=300, fingerprint=attempt)
        missing = isinstance(exc, HTTPException) and exc.status_code in {404, 405}
        if snapshot is None:
            # A manual retry also reconciles when automatic polling is disabled.
            if not missing and not (task["data"].get("worker_sync") or {}).get("state"):
                return observe_unconfirmed_stop(post, task)
            status = compute.status()
            snapshot = worker_snapshot(compute, status) if worker_online(status) else ([], False)
        if not same_execution_mode(task, compute):
            snapshot = ([], False)
        return observe_unconfirmed_stop(post, task, snapshot=snapshot, missing_endpoint=missing)
    return finish_task_stop(post, task, "worker")


def worker_job_matches_task(job: dict[str, Any], task: dict[str, Any]) -> bool:
    task_id = str(task.get("id") or "")
    if job.get("task_id") and str(job["task_id"]) != task_id:
        return False
    attempt = transcode_attempt(task)
    if attempt:
        return str(job.get("id") or job.get("job_id") or "") == attempt
    return bool(task_id and task_id in {job.get("task_id"), job.get("id"), job.get("job_id")})


def accepts_transcode_result(task: dict[str, Any], payload: dict[str, Any]) -> bool:
    if task.get("status") not in {"dispatching", "sent_to_worker", "transcoding"}:
        return False
    if transcode_attempt(task):
        return worker_job_matches_task(payload, task)
    # Legacy records have no attempt ID. A new claim without a recorded ID is not yet dispatched.
    return task["status"] != "dispatching" and (not payload.get("task_id") or payload["task_id"] == task.get("id"))


def worker_numeric_value(value: Any, default: float = 0.0) -> float:
    try:
        text = str(value).strip().rstrip("%")
        return float(text) if text else default
    except (TypeError, ValueError):
        return default


def worker_transcode_job_done(job: dict[str, Any]) -> bool:
    status = str(job.get("status") or "").strip().lower()
    if status in {"failed", "error", "cancelled", "canceled", "running", "queued"}:
        return False
    if status in {"worker_done", "completed", "done", "success", "succeeded"}:
        return True
    progress = worker_numeric_value(job.get("progress"))
    progress_percent = worker_numeric_value(job.get("progress_percent"))
    message = str(job.get("message") or job.get("last_progress_line") or "")
    return (progress >= 1 or progress_percent >= 100) and ("完成" in message or "ended" in message.lower())


def worker_done_output_path(job: dict[str, Any], task: dict[str, Any]) -> str:
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    worker_payload = data.get("worker_payload") if isinstance(data.get("worker_payload"), dict) else {}
    candidates = [
        job.get("console_output_path"),
        worker_payload.get("console_output_path"),
        job.get("output_path"),
        job.get("video_path"),
        task.get("output_path"),
    ]
    for candidate in candidates:
        path = rewrite_backend_path_to_console(str(candidate or "")) or ""
        if path:
            return path
    return ""


def worker_done_payload(job: dict[str, Any], task: dict[str, Any], output_path: str) -> dict[str, Any]:
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    worker_payload = data.get("worker_payload") if isinstance(data.get("worker_payload"), dict) else {}
    return {
        "status": "worker_done",
        "job_id": str(job.get("id") or job.get("job_id") or worker_payload.get("job_id") or ""),
        "task_id": str(task.get("id") or job.get("task_id") or ""),
        "output_path": str(job.get("output_path") or worker_payload.get("output_path") or output_path),
        "input_path": str(job.get("input_path") or worker_payload.get("input_path") or task.get("input_path") or ""),
        "console_output_path": output_path,
        "console_input_path": str(worker_payload.get("console_input_path") or task.get("input_path") or ""),
        "target_codec": str(job.get("target_codec") or task.get("target_codec") or ""),
        "progress": worker_numeric_value(job.get("progress"), 1),
        "progress_percent": worker_numeric_value(job.get("progress_percent"), 100),
        "message": str(job.get("message") or "转码完成"),
        "recovered_by": "postprocess_worker_done_watchdog",
    }


def apply_local_result(
    post: PostprocessService,
    task_id: str,
    callback_payload: dict[str, Any],
    validate_and_activate_postprocess_task: Callable[..., Any],
) -> None:
    current_task = post.get_task(task_id)
    if not current_task:
        return
    if repair_in_progress(current_task) or not accepts_transcode_result(current_task, callback_payload):
        post.add_event(task_id, "info", "worker_callback_ignored", "本地转码完成但任务已终止，忽略回调", callback_payload)
        return
    if callback_payload.get("status") == "worker_done":
        if not post.update_task(task_id, expected_status=current_task["status"], expected_updated_at=current_task.get("updated_at"),
                                status="worker_done", data={"worker_done": callback_payload}):
            return
        guarded_activation(
            post, validate_and_activate_postprocess_task, task_id,
            output_path=str(callback_payload.get("output_path") or ""),
            worker_result=callback_payload,
        )
    else:
        updated = post.update_task(
            task_id,
            expected_status=current_task["status"],
            expected_updated_at=current_task.get("updated_at"),
            status="failed",
            error_code="worker_failed",
            error_message=str(callback_payload.get("error") or "本地转码失败"),
            data={"worker_done": callback_payload},
        )
        if updated:
            post.add_event(task_id, "error", "worker_done", "本地转码任务失败", callback_payload)
