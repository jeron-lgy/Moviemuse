"""Match Worker results to controller tasks and handle local transcode completion."""

from __future__ import annotations

import threading
from collections import Counter
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from fastapi import HTTPException

from ..shared.transcode import cancel_transcode_job
from .dependencies import ComputeGateway
from .path_mapping import rewrite_backend_path_to_console
from .postprocess_service import PostprocessService, TERMINAL_TASK_STATUSES, WORKER_ACTIVE_TASK_STATUSES
from .postprocessing.repairs import repair_in_progress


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


def request_task_stop(
    post: PostprocessService, compute: ComputeGateway, task: dict[str, Any], *,
    final_status: str = "ignored", code: str = "user_cancelled", message: str = "用户手动取消",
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
                      "data": {"cancel_request": target}}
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
        return task
    target = task["data"]["cancel_request"]
    updated = post.update_task(task_id, expected_status="cancel_pending", expected_updated_at=task["updated_at"],
                               status=target["status"], error_code=target["error_code"], error_message=target["error_message"],
                               data={"worker_cancel_confirmed": True, "worker_sync": {}})
    if not updated:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    post.add_event(task_id, "info", "worker_cancel_confirmed", "已确认算力端转码停止", {"worker_job_id": attempt})
    return updated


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
