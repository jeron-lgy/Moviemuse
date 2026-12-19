"""Transcode job registry, background execution and remote result delivery."""

from __future__ import annotations

import json
import os
import queue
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
    transcode_ffmpeg_command,
    transcode_progress_message,
)
from .jobs import prune_finished_job_registry
from .path_policy import require_path_within
from .runtime import WINDOWS_CREATE_NO_WINDOW, settings
from .subtitle_service import load_subtitle_settings, map_remote_path


LocalResultHandler = Callable[[str, dict[str, Any]], None]


def postprocess_callback_headers(job: dict[str, Any] | None) -> dict[str, str]:
    token = str((job or {}).get("callback_token") or "").strip()
    return {"X-API-Key": token} if token else {}


transcode_jobs: dict[str, dict[str, Any]] = {}
transcode_jobs_lock = threading.Lock()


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
        return json.loads(json.dumps(jobs, ensure_ascii=False))


def set_transcode_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with transcode_jobs_lock:
        job = transcode_jobs.get(job_id)
        if not job:
            raise RuntimeError(f"转码任务不存在: {job_id}")
        job.update(fields)
        job["updated_at"] = time.time()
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
        existing = transcode_jobs.get(job_id)
        if existing:
            if any(existing.get(key) != job.get(key) for key in ("task_id", "input_path", "output_path", "callback_url")):
                raise HTTPException(status_code=409, detail="转码任务 ID 已被其他任务使用")
            return json.loads(json.dumps(existing, ensure_ascii=False))
        transcode_jobs[job_id] = job
        prune_finished_job_registry(transcode_jobs)
    if start:
        start_transcode_job(job_id, on_local_result)
    return transcode_job_snapshot(job_id)


def start_transcode_job(job_id: str, on_local_result: LocalResultHandler) -> None:
    threading.Thread(target=run_transcode_job_background, args=(job_id, on_local_result), daemon=True).start()


def run_transcode_job_background(job_id: str, on_local_result: LocalResultHandler) -> None:
    callback_payload: dict[str, Any] = {}
    try:
        job = set_transcode_job(job_id, status="running", started_at=time.time(), message="正在准备 ffmpeg")
        output_path = Path(str(job.get("output_path") or ""))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        duration = probe_video_duration(str(job.get("input_path") or ""))
        command = transcode_ffmpeg_command(job)
        set_transcode_job(job_id, command=command, duration=duration, message="ffmpeg 已启动")
        timeout = int(os.getenv("TRANSCODE_TIMEOUT_SECONDS", "43200"))
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=WINDOWS_CREATE_NO_WINDOW,
        )
        chunks: queue.Queue[str | None] = queue.Queue()
        if process.stderr:
            threading.Thread(target=read_process_stream, args=(process.stderr, chunks), daemon=True).start()
        stderr_tail = ""
        line_buffer = ""
        deadline = time.time() + timeout if timeout > 0 else 0
        while True:
            if deadline and time.time() > deadline and process.poll() is None:
                process.kill()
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
            timestamp_copy = copy_transcode_output_timestamps(
                str(job.get("input_path") or ""),
                str(job.get("output_path") or ""),
            )
            job = set_transcode_job(
                job_id,
                status="worker_done",
                stderr_tail=stderr_tail,
                progress=1,
                progress_percent=100,
                message="转码完成",
                returncode=returncode,
                finished_at=time.time(),
                timestamp_copy=timestamp_copy,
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
        try:
            job = set_transcode_job(job_id, status="failed", error=str(exc), message=str(exc), finished_at=time.time())
        except Exception:
            job = {"callback_url": ""}
        callback_payload = {"status": "failed", "job_id": job_id, "error": str(exc)}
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
