"""Subtitle-only recovery for a video that has already been activated."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from ...shared.subtitle_service import read_srt, write_vtt
from ...shared.transcode_output import file_identity
from ..dependencies import ComputeGateway
from ..path_mapping import rewrite_backend_path_to_console
from ..postprocess_service import PostprocessService, queue_resume_time
from ..worker_binding import matches_node


POLL_ERROR_LIMIT = 3
DISPATCH_TIMEOUT = 120
RETRYABLE_ERRORS = {
    "subtitle_failed", "subtitle_validation_failed", "subtitle_output_missing",
    "subtitle_cancelled", "subtitle_job_missing", "subtitle_job_not_found",
    "subtitle_poll_failed", "subtitle_copy_failed",
}


def repair_in_progress(task: dict[str, Any] | None) -> bool:
    return bool(task and task.get("status") == "subtitle_processing" and (task.get("data") or {}).get("subtitle_repair_only"))


def needs_recognition(task: dict[str, Any]) -> bool:
    """Offer a distinct, explicit action when a translation-only retry cannot work."""
    data = task.get("data") or {}
    failure = data.get("subtitle_failure")
    job = data.get("subtitle_status") or (failure.get("job") if isinstance(failure, dict) else {})
    errors = set(str(task.get("error_code") or "").split(";"))
    if errors & {"subtitle_job_missing", "subtitle_job_not_found"}:
        return True
    if "没有可复用的原文字幕" in str(task.get("error_message") or ""):
        return True
    return bool(isinstance(job, dict) and job.get("status") in {"failed", "cancelled", "canceled", "error"}
                and not job.get("original_srt"))


def is_repair_task(task: dict[str, Any]) -> bool:
    """A subtitle repair must not replay the original download or wash completion."""
    data = task.get("data") or {}
    return bool(data.get("subtitle_repair_attempt") or data.get("subtitle_repair_only") or data.get("subtitle_repair"))


def same_attempt(current: dict[str, Any] | None, expected: dict[str, Any]) -> bool:
    if not repair_in_progress(current):
        return False
    return all(current["data"].get(key) == expected["data"].get(key)
               for key in ("subtitle_repair_attempt", "subtitle_job_id"))


def target_matches(task: dict[str, Any], version: dict[str, Any] | None) -> bool:
    """Old tasks may only have the managed output path and the activation record."""
    if not version or not task.get("output_path") or task.get("av_id") != version.get("av_id"):
        return False
    data = task["data"]
    target = data.get("subtitle_repair_target") or {}
    activation = data.get("activation") or {}
    ids = (target.get("version_id"), data.get("version_id"), activation.get("active_version_id"))
    owner = (version.get("metadata") or {}).get("task_id")
    if owner and owner != task["id"]:
        return False
    if any(value and value != version["id"] for value in ids):
        return False
    path = Path(task["output_path"])
    imported = data.get("queue_subtitle_target")
    if imported:
        if (not isinstance(imported, dict) or not queue_resume_time(task)
                or imported.get("version_id") != version["id"] or imported.get("path") != str(path)
                or not owner or version.get("status") != "active"):
            return False
        try:
            if path.resolve() != path or file_identity(path) != imported.get("identity"):
                return False
        except (ValueError, OSError):
            return False
    return path == Path(version["path"]) and (not target or path == Path(target.get("path") or ""))


def begin_repair(post: PostprocessService, task: dict[str, Any], source_id: str, worker_limit: int, *,
                 owner: dict[str, Any] | None = None, queued: bool = False) -> dict[str, Any]:
    # A queue dispatch already claimed one worker slot inside a database transaction.
    with post.subtitle_repair_state(task["id"], worker_limit=None if queued else worker_limit) as (current, version):
        expected = "dispatching" if queued else "completed"
        if not current or current["status"] != expected or current["updated_at"] != task["updated_at"]:
            raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
        if queued and not (current["data"].get("queue_subtitle_target") and current["data"].get("dispatch_attempt")):
            raise HTTPException(status_code=409, detail="缺少成品补字幕的队列记录")
        if not target_matches(current, version):
            raise HTTPException(status_code=409, detail="原视频版本已变化或无法确认，未派发字幕补做")
        current.update(status="subtitle_processing", error_code="", error_message="")
        current["data"].update(
            **(owner or {}),
            subtitle_repair_only=True,
            subtitle_repair_target={"version_id": version["id"], "path": version["path"]},
            subtitle_repair_attempt=uuid.uuid4().hex,
            subtitle_repair_started=time.time(),
            subtitle_retry_source_job_id=source_id,
            subtitle_job_id="",
            subtitle_status={},
            worker_sync={},
            subtitle_poll_errors=0,
        )
    return current


def bind_job(post: PostprocessService, task: dict[str, Any], job: dict[str, Any], *,
             recognition: bool = False) -> dict[str, Any] | None:
    with post.subtitle_repair_state(task["id"]) as (current, version):
        if not same_attempt(current, task):
            return None
        if not target_matches(current, version):
            return None
        current["data"].update(subtitle_job_id=str(job.get("id") or job["job_id"]), subtitle_result=job, subtitle_status=job)
        if recognition:
            current["data"]["subtitle_retry_source_job_id"] = current["data"]["subtitle_job_id"]
    return current


def cancel_worker_job(post: PostprocessService, compute: ComputeGateway, task_id: str, job_id: str) -> bool:
    """Local cancellation is durable even if the worker has disappeared."""
    try:
        task = post.get_task(task_id)
        device = task["data"].get("subtitle_worker_id") if task else None
        if task and not matches_node(task, compute, compute.status() if device else {}, subtitle=True):
            raise ValueError("字幕任务属于另一台接收端")
        if compute.backend_url():
            compute.post(f"/api/subtitle/jobs/{job_id}/cancel", {"worker_id": device} if device else {}, timeout=5)
        else:
            compute.subtitles().cancel_job(job_id)
        return True
    except Exception as exc:
        post.add_event(task_id, "warning", "subtitle_cancel_unconfirmed", "字幕任务取消未获确认，后续结果将被忽略",
                       {"subtitle_job_id": job_id, "error": str(exc)})
        return False


def _publish_missing(staged: Path | None, destination: Path, staged_vtt: Path | None) -> None:
    """Link only new sidecars for an imported product. Preserve any concurrent addition."""
    if not staged or not staged_vtt:
        raise ValueError("成品补字幕需要完整的新 SRT 和 VTT")
    os.link(staged, destination)
    try:
        os.link(staged_vtt, destination.with_suffix(".vtt"))
    except OSError:
        if not destination.is_symlink() and destination.exists() and destination.samefile(staged):
            destination.unlink()
        raise


def _publish_pair(staged: Path | None, destination: Path, staged_vtt: Path | None) -> None:
    if not staged_vtt:
        if staged:
            os.replace(staged, destination)
        return
    vtt = destination.with_suffix(".vtt")
    previous = staged_vtt.with_suffix(".previous")
    had_vtt = vtt.exists()
    if had_vtt:
        shutil.copy2(vtt, previous)
    os.replace(staged_vtt, vtt)
    try:
        if staged:
            os.replace(staged, destination)
    except OSError:
        if had_vtt:
            os.replace(previous, vtt)
        else:
            vtt.unlink(missing_ok=True)
        raise


def finish_repair(
    post: PostprocessService, task: dict[str, Any], code: str, message: str, *,
    job: dict[str, Any] | None = None, staged: Path | None = None, destination: Path | None = None,
    expected_version_id: str = "", staged_vtt: Path | None = None,
) -> dict[str, Any]:
    """Publish a prepared file only while both the job and the active version still match."""
    task_id = task["id"]
    job_id = task["data"].get("subtitle_job_id") or ""
    with post.subtitle_repair_state(task_id) as (current, version):
        if not same_attempt(current, task):
            return {"status": "ignored", "reason": "stale_subtitle_repair"}
        data = current["data"]
        if not code and (
            not target_matches(current, version)
            or version["id"] != expected_version_id
            or current["output_path"] != task["output_path"]
        ):
            code, message = "subtitle_version_changed", "视频版本已变化，忽略字幕补做结果"
        if not code and not Path(current["output_path"]).is_file():
            code, message = "subtitle_output_missing", "发布字幕时视频已不存在，未写入字幕"
        if not code:
            if destination is None:
                raise ValueError("字幕补做缺少目标路径")
            if data.get("queue_subtitle_target"):
                _publish_missing(staged, destination, staged_vtt)
            else:
                _publish_pair(staged, destination, staged_vtt)
            version["has_chinese_subtitle"] = True
            data["subtitle_repair"] = {
                "status": "completed", "subtitle_job_id": job_id, "path": str(destination),
                "version_id": version["id"],
                **({"vtt_path": str(destination.with_suffix(".vtt"))} if staged_vtt else {}),
            }
        data.setdefault("subtitle_repair_attempt", uuid.uuid4().hex)
        data["subtitle_repair_only"] = False
        data["subtitle_poll_errors"] = 0
        if job is not None:
            data["subtitle_status"] = job
        data["subtitle_failure"] = {
            "error_code": code, "message": message, "subtitle_job_id": job_id,
        } if code else {}
        warnings = [data.get(key) for key in ("subtitle_failure", "old_version_trash_failure", "source_trash_failure")]
        current.update(
            status="completed",
            error_code=";".join(item["error_code"] for item in warnings if item and item.get("error_code")),
            error_message="；".join(item["message"] for item in warnings if item and item.get("message")),
        )
    post.add_event(task_id, "warning" if code else "info", code or "subtitle_retry_completed",
                   message or "字幕补做完成，已关联到原视频版本",
                   {"subtitle_job_id": job_id, "target": data.get("subtitle_repair_target")})
    return {"status": "completed", "task": current, "subtitle_failure": message,
            "subtitle_path": "" if code else str(destination)}


def complete_job(
    post: PostprocessService, task: dict[str, Any], job: dict[str, Any], validate: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    job_id = str(job.get("id") or job.get("job_id") or "")
    if not job_id or job_id != task["data"].get("subtitle_job_id"):
        return {"status": "ignored", "reason": "subtitle_job_mismatch"}
    current = post.get_task(task["id"])
    if not same_attempt(current, task):
        return {"status": "ignored", "reason": "stale_subtitle_repair"}
    version = post.active_version(current["av_id"])
    if not target_matches(current, version):
        return finish_repair(post, task, "subtitle_version_changed", "视频版本已变化，忽略字幕补做结果")
    status = job.get("status")
    if status in {"cancelled", "canceled"}:
        return finish_repair(post, task, "subtitle_cancelled", "字幕补做已取消，视频成品保持不变", job=job)
    if status != "completed":
        message = str(job.get("error") or job.get("message") or "字幕补做失败")
        return finish_repair(post, task, "subtitle_failed", message, job=job)

    output = job.get("translated_srt") or job.get("bilingual_srt")
    if not isinstance(output, str) or not output.strip():
        return finish_repair(post, task, "subtitle_output_missing", "补做任务没有返回翻译字幕", job=job)
    video = Path(current["output_path"])
    source = Path(rewrite_backend_path_to_console(output) or output)
    destination = video.with_name(f"{video.stem}.zh-CN.srt")
    staged = None
    try:
        if not video.is_file() or not source.is_file():
            return finish_repair(post, task, "subtitle_output_missing", "视频或补做字幕文件不存在", job=job)
        if source != destination:
            with tempfile.NamedTemporaryFile(dir=video.parent, suffix=".srt", delete=False) as temp:
                staged = Path(temp.name)
            shutil.copy2(source, staged)
        try:
            validation = validate(str(staged or source), video_path=str(video))
        except Exception as exc:
            return finish_repair(post, task, "subtitle_validation_failed", f"字幕校验失败：{exc}", job=job)
        if not validation.get("ok"):
            return finish_repair(post, task, "subtitle_validation_failed",
                                 str(validation.get("reason") or "字幕校验失败"), job=job)
        # Derive the companion from the validated cues, never a second unverified worker path.
        with tempfile.TemporaryDirectory(dir=video.parent, prefix=".moviemuse-repair-") as folder:
            vtt = None
            if task["data"].get("queue_subtitle_target") or job.get("translated_vtt") or destination.with_suffix(".vtt").exists():
                vtt = Path(folder) / "translated.vtt"
                write_vtt(vtt, read_srt(staged or source))
            return finish_repair(post, task, "", "", job=job, staged=staged, destination=destination,
                                 staged_vtt=vtt, expected_version_id=version["id"])
    except (OSError, ValueError) as exc:
        return finish_repair(post, task, "subtitle_copy_failed", f"字幕校验或保存失败：{exc}", job=job)
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError as exc:
                post.add_event(task["id"], "warning", "subtitle_temp_cleanup_failed",
                               "补做字幕临时文件清理失败", {"path": str(staged), "error": str(exc)})


def poll_repair(
    post: PostprocessService, task: dict[str, Any],
    fetch: Callable[[str], dict[str, Any] | None], validate: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Repair results never enter the video activation or trash workflow."""
    data = task["data"]
    job_id = data.get("subtitle_job_id")
    if not job_id:
        if time.time() - float(data.get("subtitle_repair_started") or 0) < DISPATCH_TIMEOUT:
            return {"status": "dispatching"}
        return finish_repair(post, task, "subtitle_job_missing", "字幕补做未取得任务 ID，请重试")
    if not target_matches(task, post.active_version(task["av_id"])):
        return finish_repair(post, task, "subtitle_version_changed", "视频版本已变化，忽略字幕补做结果")
    try:
        job = fetch(job_id)
    except (FileNotFoundError, HTTPException) as exc:
        if isinstance(exc, FileNotFoundError) or exc.status_code == 404:
            job = None
        else:
            return poll_error(post, task, str(exc.detail))
    except Exception as exc:
        return poll_error(post, task, str(exc))
    if not job:
        return finish_repair(post, task, "subtitle_job_not_found", "算力端找不到字幕补做任务，请重试")
    if not isinstance(job, dict) or str(job.get("id") or job.get("job_id") or "") != job_id:
        return poll_error(post, task, "算力端返回了不同的字幕任务 ID")
    status = str(job.get("status") or "")
    if status in {"completed", "failed", "error", "cancelled", "canceled"}:
        return complete_job(post, task, job, validate)
    if status not in {"queued", "running", "translating", "translation_queued"}:
        return poll_error(post, task, f"无法识别的字幕任务状态：{status}")
    with post.subtitle_repair_state(task["id"]) as (current, _):
        if not same_attempt(current, task):
            return {"status": "ignored"}
        current["data"].update(subtitle_status=job, subtitle_poll_errors=0)
    return {"status": status}


def poll_error(post: PostprocessService, task: dict[str, Any], message: str) -> dict[str, Any]:
    with post.subtitle_repair_state(task["id"]) as (current, _):
        if not same_attempt(current, task):
            return {"status": "ignored"}
        count = int(current["data"].get("subtitle_poll_errors") or 0) + 1
        current["data"]["subtitle_poll_errors"] = count
    if count >= POLL_ERROR_LIMIT:
        return finish_repair(post, task, "subtitle_poll_failed", f"字幕补做连续查询失败，请重试：{message}")
    post.add_event(task["id"], "warning", "subtitle_poll_failed", "字幕补做暂时无法查询，下次轮询继续",
                   {"attempt": count, "error": message})
    return {"status": "poll_error", "error": message}
