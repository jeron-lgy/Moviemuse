"""Match Worker results to controller tasks and handle local transcode completion."""

from __future__ import annotations

from typing import Any, Callable

from .path_mapping import rewrite_backend_path_to_console
from .postprocess_service import PostprocessService


POSTPROCESS_TERMINAL_STATUSES = {"completed", "failed", "ignored", "expired", "conflict"}


def postprocess_task_is_terminal(task: dict[str, Any] | None) -> bool:
    return str((task or {}).get("status") or "") in POSTPROCESS_TERMINAL_STATUSES


WORKER_ACTIVE_TASK_STATUSES = {
    "dispatching",
    "sent_to_worker",
    "transcoding",
    "worker_done",
    "transcode_validating",
    "transcode_done",
    "subtitle_processing",
    "subtitle_validating",
}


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


def worker_job_matches_task(job: dict[str, Any], task: dict[str, Any]) -> bool:
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    worker_result = data.get("worker_result") if isinstance(data.get("worker_result"), dict) else {}
    worker_job_id = str(data.get("worker_job_id") or worker_result.get("job_id") or "")
    task_id = str(task.get("id") or "")
    job_ids = {str(job.get("id") or ""), str(job.get("job_id") or ""), str(job.get("task_id") or "")}
    return bool((worker_job_id and worker_job_id in job_ids) or (task_id and task_id in job_ids))


def worker_numeric_value(value: Any, default: float = 0.0) -> float:
    try:
        text = str(value).strip().rstrip("%")
        return float(text) if text else default
    except (TypeError, ValueError):
        return default


def worker_transcode_job_done(job: dict[str, Any]) -> bool:
    status = str(job.get("status") or "").strip().lower()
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
    if postprocess_task_is_terminal(current_task):
        post.add_event(task_id, "info", "worker_callback_ignored", "本地转码完成但任务已终止，忽略回调", callback_payload)
        return
    if callback_payload.get("status") == "worker_done":
        validate_and_activate_postprocess_task(
            task_id,
            output_path=str(callback_payload.get("output_path") or ""),
            worker_result=callback_payload,
        )
    else:
        post.update_task(
            task_id,
            status="failed",
            error_code="worker_failed",
            error_message=str(callback_payload.get("error") or "本地转码失败"),
            data={"worker_done": callback_payload},
        )
        post.add_event(task_id, "error", "worker_done", "本地转码任务失败", callback_payload)
