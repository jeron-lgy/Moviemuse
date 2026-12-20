"""Transcode job registry, background execution and remote result delivery."""

from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import HTTPException

from .ffmpeg import (
    append_tail,
    copy_transcode_output_timestamps,
    normalize_transcode_settings_payload,
    parse_ffmpeg_progress_line,
    probe_video_duration,
    read_process_stream,
    run_ffprobe,
    transcode_ffmpeg_command,
    transcode_progress_message,
)
from .jobs import prune_finished_job_registry
from .path_policy import require_path_within
from .runtime import WINDOWS_CREATE_NO_WINDOW, settings
from .subtitle_service import load_subtitle_settings, map_remote_path
from .transcode_output import check_video_streams, file_identity, publish_output, stage_command, staging_path
from .transcode_store import TERMINAL, TranscodeStore


LocalResultHandler = Callable[[str, dict[str, Any]], None]


def postprocess_callback_headers(job: dict[str, Any] | None) -> dict[str, str]:
    token = str((job or {}).get("callback_token") or "").strip()
    return {"X-API-Key": token} if token else {}


transcode_jobs: dict[str, dict[str, Any]] = {}
transcode_jobs_lock = threading.RLock()
# Process handles never enter the JSON registry. Only stop a child owned by this runtime.
_transcode_processes: dict[str, subprocess.Popen] = {}


_store: TranscodeStore | None = None
_last_checkpoint: dict[str, float] = {}


def initialize_transcode_jobs() -> TranscodeStore:
    global _store
    data_dir = settings()[2]
    with transcode_jobs_lock:
        if _store is None or _store.path.parent != data_dir:
            store = TranscodeStore(data_dir)
            restored = store.restore()
            transcode_jobs.clear()
            transcode_jobs.update(restored)
            _last_checkpoint.clear()
            _store = store
        return _store


def _checkpoint(job: dict[str, Any], *, force: bool = False, required: bool = False) -> None:
    key = job["id"]
    if _store is None or key not in _last_checkpoint:
        return
    now = time.monotonic()
    if not force and now - _last_checkpoint[key] < 5:
        return
    try:
        _store.save(job)
    except Exception:
        if required:
            raise
        # Never prevent an attempted stop, or turn an already published file into a failure.
        logging.getLogger(__name__).exception("转码任务记录写入失败 %s", key)
    _last_checkpoint[key] = now


def public_transcode_job(job: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in job.items() if k not in {"callback_token", "callback_url", "publication"}}


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def cancel_transcode_job(job_id: str, task_id: str) -> dict[str, Any]:
    identity = {"job_id": job_id, "task_id": task_id}
    with transcode_jobs_lock:
        job = transcode_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="转码任务不存在")
        if not task_id or job.get("task_id") != task_id:
            raise HTTPException(status_code=409, detail="转码任务归属不匹配")
        if job["status"] in {"cancelled", "failed", "worker_done"}:
            return {**identity, "status": job["status"]}
        process = _transcode_processes.get(job_id)
        job.update(status="cancelling", message="正在终止转码", updated_at=time.time())
        _checkpoint(job, force=True)
    if process is not None:
        try:
            _stop_process(process)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if process.poll() is None:
                raise HTTPException(status_code=503, detail="尚未确认 FFmpeg 退出，请重试取消") from exc
    with transcode_jobs_lock:
        job.update(status="cancelled", message="转码已取消", updated_at=time.time(), finished_at=time.time())
        _checkpoint(job, force=True)
        if process is not None and _transcode_processes.get(job_id) is process:
            _transcode_processes.pop(job_id, None)
    return {**identity, "status": "cancelled"}


def transcode_job_snapshot(job_id: str) -> dict[str, Any]:
    with transcode_jobs_lock:
        job = transcode_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="转码任务不存在")
        return json.loads(json.dumps(job, ensure_ascii=False))


def transcode_jobs_payload(limit: int | None = None) -> list[dict[str, Any]]:
    with transcode_jobs_lock:
        jobs = sorted(transcode_jobs.values(), key=lambda item: float(item.get("created_at") or 0), reverse=True)
        if limit:
            jobs = jobs[: max(1, min(500, int(limit)))]
        return json.loads(json.dumps([public_transcode_job(job) for job in jobs], ensure_ascii=False))


def set_transcode_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with transcode_jobs_lock:
        job = transcode_jobs.get(job_id)
        if not job:
            raise RuntimeError(f"转码任务不存在: {job_id}")
        if job.get("status") in {"cancelling", "cancelled"}:
            return dict(job)
        job.update(fields)
        job["updated_at"] = time.time()
        _checkpoint(job, force="status" in fields or "publication" in fields,
                    required=fields.get("status") == "running" or "publication" in fields)
        return json.loads(json.dumps(job, ensure_ascii=False))


def create_transcode_job(payload: dict[str, Any], *, on_local_result: LocalResultHandler, start: bool = True) -> dict[str, Any]:
    payload = normalize_transcode_settings_payload(payload)
    input_path = str(payload.get("input_path") or payload.get("video_path") or "").strip()
    output_path = str(payload.get("output_path") or "").strip()
    if not input_path:
        raise HTTPException(status_code=400, detail="缺少 input_path")
    if not output_path:
        raise HTTPException(status_code=400, detail="缺少 output_path")
    _, _, data_dir = settings()
    compute_settings = load_subtitle_settings(data_dir)
    try:
        input_path = str(
            require_path_within(
                map_remote_path(input_path, compute_settings),
                compute_settings.allowed_media_dirs,
                "转码输入路径",
            )
        )
        output_path = str(
            require_path_within(
                map_remote_path(output_path, compute_settings),
                compute_settings.allowed_media_dirs,
                "转码输出路径",
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if Path(input_path) == Path(output_path):
        raise HTTPException(status_code=400, detail="转码输入与输出路径不能相同")
    job_id = str(payload.get("job_id") or uuid.uuid4().hex)
    ffmpeg_mode = str(payload.get("ffmpeg_mode") or "").strip().lower()
    if ffmpeg_mode not in {"standard", "custom"}:
        ffmpeg_mode = "custom" if bool(payload.get("ffmpeg_custom_enabled")) else "standard"
    job = {
        "id": job_id,
        "task_id": str(payload.get("task_id") or ""),
        "av_id": str(payload.get("av_id") or ""),
        "status": "queued",
        "input_path": input_path,
        "output_path": output_path,
        "target_codec": str(payload.get("target_codec") or "av1"),
        "target_encoder": str(payload.get("target_encoder") or ""),
        "crf": int(payload.get("crf") or 36),
        "preset": str(payload.get("preset") or "p1"),
        "preset_flag": str(payload.get("preset_flag") or "-preset"),
        "ffmpeg_mode": ffmpeg_mode,
        "ffmpeg_standard_enabled": ffmpeg_mode == "standard",
        "ffmpeg_custom_enabled": ffmpeg_mode == "custom",
        "ffmpeg_custom_template": str(payload.get("ffmpeg_custom_template") or ""),
        "ffmpeg_standard_command": str(payload.get("ffmpeg_standard_command") or ""),
        "callback_url": str(payload.get("callback_url") or ""),
        "callback_token": str(payload.get("callback_token") or ""),
        "error": "",
        "command": [],
        "stderr_tail": "",
        "last_progress_line": "",
        "message": "等待启动",
        "progress": 0,
        "progress_percent": 0,
        "duration": 0,
        "processed_seconds": 0,
        "frame": 0,
        "fps": 0,
        "speed": "",
        "bitrate": "",
        "size": "",
        "returncode": None,
        "created_at": time.time(),
        "updated_at": time.time(),
        "started_at": 0,
        "finished_at": 0,
        "timestamp_copy": {},
    }
    with transcode_jobs_lock:
        try:
            store = initialize_transcode_jobs()
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(status_code=503, detail="接收端任务存储不可用") from exc
        existing = transcode_jobs.get(job_id)
        if existing:
            if (any(existing.get(key) != job.get(key) for key in ("task_id", "input_path", "output_path"))
                    or ("callback_url" in existing and existing["callback_url"] != job["callback_url"])):
                raise HTTPException(status_code=409, detail="转码任务 ID 已被其他任务使用")
            return json.loads(json.dumps(existing, ensure_ascii=False))
        if any(item.get("status") not in TERMINAL and Path(item["output_path"]) == Path(output_path)
               for item in transcode_jobs.values()):
            raise HTTPException(status_code=409, detail="已有转码任务正在写入该目标")
        pending = {**transcode_jobs, job_id: job}
        prune_finished_job_registry(pending)
        removed = transcode_jobs.keys() - pending.keys()
        try:
            store.save(job, removed)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="无法保存转码任务，未启动 FFmpeg") from exc
        for key in removed:
            transcode_jobs.pop(key)
            _last_checkpoint.pop(key, None)
        transcode_jobs[job_id] = job
        _last_checkpoint[job_id] = time.monotonic()
    if start:
        start_transcode_job(job_id, on_local_result)
    return transcode_job_snapshot(job_id)


def start_transcode_job(job_id: str, on_local_result: LocalResultHandler) -> None:
    threading.Thread(target=run_transcode_job_background, args=(job_id, on_local_result), daemon=True).start()


def run_transcode_job_background(job_id: str, on_local_result: LocalResultHandler) -> None:
    callback_payload: dict[str, Any] = {}
    process = None
    error_code = "transcode_failed"
    try:
        with transcode_jobs_lock:
            current = transcode_jobs[job_id]
            if current.get("status", "queued") != "queued":
                return
            output_path = Path(current["output_path"])
            temporary = staging_path(output_path)
            job = set_transcode_job(job_id, status="running", started_at=time.time(),
                                    temporary_path=str(temporary), message="正在准备 ffmpeg")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(output_path):
            raise FileExistsError("目标文件已存在，未覆盖，请核对文件后重试")
        duration = probe_video_duration(str(job.get("input_path") or ""))
        command = stage_command(
            transcode_ffmpeg_command({**job, "output_path": str(temporary)}), temporary, output_path,
        )
        set_transcode_job(job_id, command=command, duration=duration, message="ffmpeg 已启动")
        timeout = int(os.getenv("TRANSCODE_TIMEOUT_SECONDS", "43200"))
        # Serialize the last cancellation check with spawning and registering the child.
        with transcode_jobs_lock:
            if transcode_jobs[job_id]["status"] != "running":
                return
            process = subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=WINDOWS_CREATE_NO_WINDOW,
            )
            _transcode_processes[job_id] = process
        chunks: queue.Queue[str | None] = queue.Queue()
        if process.stderr:
            threading.Thread(target=read_process_stream, args=(process.stderr, chunks), daemon=True).start()
        stderr_tail = ""
        line_buffer = ""
        deadline = time.time() + timeout if timeout > 0 else 0
        while True:
            if deadline and time.time() > deadline and process.poll() is None:
                _stop_process(process)
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                chunk = chunks.get(timeout=0.5)
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue
            if chunk is None:
                if process.poll() is not None:
                    break
                continue
            stderr_tail = append_tail(stderr_tail, chunk)
            if chunk in {"\r", "\n"}:
                line = line_buffer.strip()
                line_buffer = ""
                if not line:
                    set_transcode_job(job_id, stderr_tail=stderr_tail)
                    continue
                progress_fields = parse_ffmpeg_progress_line(line, duration)
                if progress_fields.get("duration"):
                    duration = float(progress_fields["duration"])
                update_fields = {"stderr_tail": stderr_tail, "last_progress_line": line}
                update_fields.update(progress_fields)
                if progress_fields:
                    temp_job = {**job, **update_fields}
                    update_fields["message"] = transcode_progress_message(temp_job)
                set_transcode_job(job_id, **update_fields)
            else:
                line_buffer += chunk
        if line_buffer.strip():
            line = line_buffer.strip()
            progress_fields = parse_ffmpeg_progress_line(line, duration)
            update_fields = {"stderr_tail": stderr_tail, "last_progress_line": line}
            update_fields.update(progress_fields)
            if progress_fields:
                temp_job = {**job, **update_fields}
                update_fields["message"] = transcode_progress_message(temp_job)
            set_transcode_job(job_id, **update_fields)
        returncode = process.wait()
        if transcode_job_snapshot(job_id)["status"] in {"cancelling", "cancelled"}:
            return
        if returncode != 0:
            message = f"ffmpeg 退出码 {returncode}"
            job = set_transcode_job(
                job_id,
                status="failed",
                error=message,
                stderr_tail=stderr_tail,
                message=message,
                returncode=returncode,
                finished_at=time.time(),
            )
            callback_payload = {"status": "failed", "job_id": job_id, "error": message, "stderr_tail": stderr_tail}
        else:
            error_code = "invalid_output"
            before = file_identity(temporary)
            check = check_video_streams(temporary, run_ffprobe(temporary), job.get("target_codec", ""), lambda: duration)
            if not check["ok"]:
                raise ValueError(check["reason"])
            if file_identity(temporary) != before:
                raise ValueError("校验期间临时文件发生变化")
            with temporary.open("r+b") as stream:
                os.fsync(stream.fileno())
            timestamp_copy = copy_transcode_output_timestamps(job["input_path"], str(temporary))
            identity = file_identity(temporary)
            if any(identity[key] != before[key] for key in ("device", "inode", "size")):
                raise ValueError("校验后临时文件发生变化")
            error_code = "publish_failed"
            with transcode_jobs_lock:
                if transcode_jobs[job_id]["status"] != "running":
                    return
                # Commit proof before the no-replace operation. A restart between the two
                # commits can then distinguish our verified file from an unrelated one.
                set_transcode_job(job_id, publication=identity)
                publish_output(temporary, output_path, identity)
                timestamp_copy["target_path"] = str(output_path)
                job = set_transcode_job(
                    job_id, status="worker_done", stderr_tail=stderr_tail, progress=1,
                    progress_percent=100, message="转码完成", returncode=returncode,
                    finished_at=time.time(), timestamp_copy=timestamp_copy,
                )
            callback_payload = {
                "status": "worker_done",
                "job_id": job_id,
                "output_path": job.get("output_path", ""),
                "input_path": job.get("input_path", ""),
                "console_output_path": job.get("console_output_path", ""),
                "console_input_path": job.get("console_input_path", ""),
                "target_codec": job.get("target_codec", ""),
                "progress": job.get("progress", 1),
                "progress_percent": job.get("progress_percent", 100),
                "timestamp_copy": timestamp_copy,
            }
    except Exception as exc:
        if process is not None and process.poll() is None:
            _stop_process(process)
        try:
            if isinstance(exc, FileExistsError):
                error_code = "output_conflict"
            job = set_transcode_job(job_id, status="failed", error_code=error_code,
                                    error=str(exc), message=str(exc), finished_at=time.time())
        except Exception:
            job = {"callback_url": ""}
        callback_payload = {"status": "failed", "job_id": job_id, "error": str(exc)}
    finally:
        with transcode_jobs_lock:
            if process is not None and _transcode_processes.get(job_id) is process and process.poll() is not None:
                _transcode_processes.pop(job_id, None)
    if job.get("status") in {"cancelling", "cancelled"}:
        return
    if callback_payload["status"] == "failed":
        callback_payload.update(temporary_path=job.get("temporary_path", ""), error_code=job.get("error_code", ""))
    callback_url = str((job or {}).get("callback_url") or "")
    if callback_url:
        try:
            with httpx.Client(timeout=60, follow_redirects=True) as client:
                response = client.post(callback_url, headers=postprocess_callback_headers(job), json=callback_payload)
                response.raise_for_status()
        except Exception as exc:
            try:
                set_transcode_job(job_id, callback_error=str(exc))
            except Exception:
                pass
    else:
        task_id = str((job or {}).get("task_id") or "")
        if task_id:
            try:
                on_local_result(task_id, callback_payload)
            except Exception as exc:
                try:
                    set_transcode_job(job_id, callback_error=str(exc))
                except Exception:
                    pass
