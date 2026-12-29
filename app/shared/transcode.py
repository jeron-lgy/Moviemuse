"""Transcode job registry, background execution and remote result delivery."""

from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
from contextlib import contextmanager, nullcontext
import subprocess
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import HTTPException

from . import publication_archive as archive
from .compute_protocol import VERSION, require_version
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
from .metrics import worker_safe_concurrency_limits
from .path_policy import require_path_within
from .runtime import WINDOWS_CREATE_NO_WINDOW, settings, worker_id
from .subtitle_service import load_subtitle_settings, map_remote_path
from .transcode_output import check_video_streams, file_identity, output_digest, publish_output, stage_command, staging_path
from .transcode_store import TERMINAL, TranscodeStore
from .transcode_storage import (
    SpaceReservation, StorageError, check_recorded_output, check_space, estimate_output_bytes,
    inspect_artifact, inspect_file, volume_status,
)


LocalResultHandler = Callable[[str, dict[str, Any]], None]


def postprocess_callback_headers(job: dict[str, Any] | None) -> dict[str, str]:
    token = str((job or {}).get("callback_token") or "").strip()
    return {"X-API-Key": token} if token else {}


transcode_jobs: dict[str, dict[str, Any]] = {}
transcode_jobs_lock = threading.RLock()
# Process handles never enter the JSON registry. Only stop a child owned by this runtime.
_transcode_processes: dict[str, Any] = {}
# All three collections are protected by transcode_jobs_lock. A reservation covers
# preparation, child execution and publication, but not a slow controller callback.
_waiting: dict[str, LocalResultHandler] = {}
_executing: set[str] = set()


_store: TranscodeStore | None = None
_last_checkpoint: dict[str, float] = {}
_storage_unavailable = False


def start_transcode_storage() -> None:
    global _storage_unavailable
    try:
        initialize_transcode_jobs()
    except (OSError, sqlite3.Error):
        _storage_unavailable = True
        logging.getLogger(__name__).exception("转码任务库暂不可用，暂停转码接单，保留其他服务")


def initialize_transcode_jobs() -> TranscodeStore:
    global _store, _storage_unavailable
    data_dir = settings()[2].absolute()
    with transcode_jobs_lock:
        if _storage_unavailable and _store is not None and _store.path.parent == data_dir:
            # Reloading receipts while a child owns a path would mark live work interrupted.
            if (_executing or _waiting or _transcode_processes
                    or any(job["status"] not in TERMINAL for job in transcode_jobs.values())):
                raise sqlite3.OperationalError("等待运行中的任务停止后再恢复任务库")
        if _store is None or _store.path.parent != data_dir or _storage_unavailable:
            store = TranscodeStore(data_dir)
            restored = store.restore()
            transcode_jobs.clear()
            transcode_jobs.update(restored)
            _last_checkpoint.clear()
            _waiting.clear()
            _store = store
        _storage_unavailable = False
        return _store


@contextmanager
def _storage_access():
    global _storage_unavailable
    try:
        yield initialize_transcode_jobs()
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.Error):
            _storage_unavailable = True
        raise HTTPException(status_code=503, detail="转码任务库或文件不可用，请检查磁盘、权限和锁定状态") from exc


def _artifact_busy(record: dict[str, Any]) -> bool:
    key = record["id"]
    with transcode_jobs_lock:
        if key in _executing or key in _waiting or key in _transcode_processes:
            return True
        paths = {Path(record["temporary_path"]), Path(record["output_path"])}
        return any(job.get("status") not in TERMINAL and (
            job.get("id") == key or any(Path(job.get(field) or "") in paths
                                        for field in ("temporary_path", "output_path", "input_path"))
        ) for job in transcode_jobs.values())


def transcode_storage_report() -> dict[str, Any]:
    with _storage_access() as store:
        roots = load_subtitle_settings(store.path.parent).allowed_media_dirs
        artifacts = [inspect_artifact(row, roots, _artifact_busy(row)) for row in store.artifacts()]
        for item in artifacts:
            item["artifact_id"] = Path(item["temporary_path"]).name
        artifacts = [item for item in artifacts if item["temporary"]["state"] != "missing"
                     or item["output"]["state"] != "missing"]
        with transcode_jobs_lock:
            pending = sum(_historical(job, False) for job in transcode_jobs.values())
            archived = sum(_historical(job, True) for job in transcode_jobs.values())
        return {
            "database": dict(store.health),
            "publication_pending": pending,
            "publication_archived": archived,
            "volumes": [volume_status(store.path.parent, data=True), *(volume_status(root) for root in roots)],
            "artifacts": artifacts,
            "temporary_bytes": sum(item["temporary"].get("size", 0) for item in artifacts),
        }


def manage_transcode_artifact(payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action")
    if action not in ("clean", "verify", "keep") or (action != "verify" and payload.get("confirmed") is not True):
        raise HTTPException(status_code=400, detail="需要明确确认本次文件操作")
    with _storage_access() as store:
        roots = load_subtitle_settings(store.path.parent).allowed_media_dirs
        record = next((row for row in store.artifacts()
                       if row["id"] == payload.get("job_id") and row["task_id"] == payload.get("task_id")
                       and Path(row["temporary_path"]).name == payload.get("artifact_id")), None)
        if not record:
            raise HTTPException(status_code=404, detail="未找到对应的异常文件记录")
        with transcode_jobs_lock:
            item = inspect_artifact(record, roots, _artifact_busy(record))
            selected = item["temporary" if action == "clean" else "output"]
            if (item["busy"] or not selected.get("stamp") or selected["stamp"] != payload.get("stamp")):
                raise HTTPException(status_code=409, detail="任务仍在执行或文件已变化，请刷新后核对")
            if action == "clean":
                if not item["can_clean"]:
                    raise HTTPException(status_code=409, detail="无法确认临时文件归属，拒绝清理")
                temporary = Path(record["temporary_path"])
                # Recheck after probing the destination, which can block on a remote share.
                if inspect_file(temporary, roots) != selected:
                    raise HTTPException(status_code=409, detail="临时文件已变化，请重新核对")
                temporary.unlink()
                if item["output"]["state"] == "missing":
                    store.forget_artifact(record["temporary_path"])
                return {"status": "cleaned", "bytes": selected["size"]}
            if action == "keep":
                if item["temporary"]["state"] != "missing":
                    raise HTTPException(status_code=409, detail="请先核对该任务的临时文件")
                store.forget_artifact(record["temporary_path"])
                return {"status": "kept"}
        return check_recorded_output(record, roots)


def _checkpoint(job: dict[str, Any], *, force: bool = False, required: bool = False) -> None:
    global _storage_unavailable
    key = job["id"]
    if _store is None or key not in _last_checkpoint:
        return
    now = time.monotonic()
    if not force and now - _last_checkpoint[key] < 5:
        return
    try:
        _store.save(job)
        _store.health["write_failed"] = False
    except Exception as exc:
        if isinstance(exc, sqlite3.Error):
            _storage_unavailable = True
        _store.health["write_failed"] = True
        if required:
            raise
        # Never prevent an attempted stop, or turn an already published file into a failure.
        logging.getLogger(__name__).exception("转码任务记录写入失败 %s", key)
    _last_checkpoint[key] = now


def public_transcode_job(job: dict[str, Any]) -> dict[str, Any]:
    data = {k: v for k, v in job.items() if k not in {"callback_token", "callback_url", "publication"}}
    if isinstance(job.get("publication"), dict):
        data["publication_size"] = job["publication"].get("size")
    return data


def _launch_ffmpeg(command: list[str]):
    if os.name == "nt":
        from .windows_encoder import WindowsEncoder
        return WindowsEncoder(command)
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, creationflags=WINDOWS_CREATE_NO_WINDOW)


def _stop_process(process) -> None:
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
        _waiting.pop(job_id, None)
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


def accept_library_receipt(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from .library_receipt import next_receipt
    previous = transcode_job_snapshot(job_id)
    try:
        updated = next_receipt(previous, payload)
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(409, "标准库交接凭据、状态或文件不相符") from exc
    with transcode_jobs_lock, _storage_access() as store:
        job = transcode_jobs.get(job_id)
        if (not job or job != previous or _artifact_busy(job)
                or store.health.get("history_complete") is False):
            raise HTTPException(409, "任务仍在使用、记录已变化或历史不完整")
        if previous != updated:
            archive.clear_flags(updated)
            store.save(updated)
            transcode_jobs[job_id] = updated
        return dict(updated["library_receipt"])


def _historical(job, archived):
    return (job.get("publication_recheck") is True and job.get("status") == "failed"
            and job.get("error_code") == "worker_output_unconfirmed" and not job.get("library_receipt")
            and bool(job.get("publication_archived")) == archived)


def _history_store():
    if (_storage_unavailable or not _store or _store.path.parent != settings()[2].absolute()
            or not _store.health.get("history_complete") or _store.health.get("write_failed")):
        raise HTTPException(409, "原转码回执库不完整，暂不更新历史回执")
    return _store


def historical_publications(archived=False):
    """Return detached candidates only. Startup never hashes historical outputs."""
    with transcode_jobs_lock:
        _history_store()
        return [transcode_job_snapshot(key) for key, job in transcode_jobs.items() if _historical(job, archived)]


def history_available(previous):
    path = Path(previous["output_path"])
    with transcode_jobs_lock:
        return (transcode_jobs.get(previous["id"]) == previous
                and not _artifact_busy(dict(previous, temporary_path=previous.get("temporary_path") or path))
                and not any(other.get("id") != previous["id"] and other.get("publication")
                            and Path(other.get("output_path") or "") == path for other in transcode_jobs.values()))


def set_historical_archive(previous_jobs, archived: bool, reason: str, *,
                           expected_stamps=None, commit_guard=nullcontext) -> int:
    """Change reminder visibility only. Never replace the underlying success or its recheck evidence."""
    if not previous_jobs or type(archived) is not bool:
        raise ValueError("缺少历史回执或归档状态")
    keys = [job["id"] for job in previous_jobs]
    if len(set(keys)) != len(keys):
        raise ValueError("历史回执有重复")
    with transcode_jobs_lock:
        store = _history_store()
        device = worker_id()
        for job in previous_jobs:
            if (job.get("worker_id") != device or not _historical(job, not archived)
                    or archived and reason != "manual" and job.get("publication_restored")
                    or transcode_jobs.get(job["id"]) != job or archived and not history_available(job)):
                raise ValueError("历史回执或归档状态已变化")

    # SMB lookups can block. Do not hold the job lock while probing a whole batch.
    # Restoring a reminder never requires the original file to be accessible.
    roots = load_subtitle_settings(store.path.parent).allowed_media_dirs if archived else ()
    observations = {job["id"]: archive.observe(job, roots) for job in previous_jobs} if archived else {}
    if archived and expected_stamps is not None and observations != expected_stamps:
        raise ValueError("归档前成品已变化，请重新预览")
    if archived and reason != "manual" and any(observations.values()):
        raise ValueError("原成品仍在，无法自动归档")

    # The caller checks admission under its own lock first, after all SMB reads.
    with commit_guard(), transcode_jobs_lock:
        if (_history_store() is not store or device != worker_id()
                or any(transcode_jobs.get(job["id"]) != job or archived and not history_available(job)
                       for job in previous_jobs)):
            raise ValueError("历史回执或设备已变化")
        when = store.set_historical_archive(previous_jobs, archived, reason, observations)
        for key in keys:
            archive.clear_flags(transcode_jobs[key])
            if archived:
                transcode_jobs[key].update(archive.flags(reason, when))
            else:
                transcode_jobs[key]["publication_restored"] = True
    return len(keys)


def confirm_historical_publication(previous, stamp, digest):
    """Record a content match. Never dispatch, publish, invoke the controller or grant decode approval."""
    from .av1_validation import DecodeVerifier
    path = Path(previous["output_path"])
    with transcode_jobs_lock:
        if (_storage_unavailable or not _store or _store.path.parent != settings()[2].absolute()
                or not _store.health.get("history_complete") or _store.health.get("write_failed")
                or not history_available(previous) or not _historical(previous, False)
                or previous.get("worker_id") != worker_id() or not digest or digest != previous.get("output_sha256")
                or path.lstat().st_nlink != 1 or DecodeVerifier.stamp(path) != stamp):
            raise ValueError("核对期间成品或回执变化")
        current = file_identity(path)
        if (tuple(current[key] for key in ("device", "inode", "size", "mtime_ns")) != stamp[:4]
                or current["size"] != previous["publication"]["size"]
                or current["mtime_ns"] != previous["publication"]["mtime_ns"]
                or DecodeVerifier.stamp(path) != stamp):
            raise ValueError("发布记录与成品不一致")
        updated = _store.rebind_historical_publication(previous, current)
        transcode_jobs[previous["id"]] = updated


def reconfirm_publication(previous: dict[str, Any], stamp: tuple) -> bool:
    """Called only after the job-bound verifier read and decoded the exact published bytes."""
    from .av1_validation import DecodeVerifier

    path = Path(previous["output_path"])
    current = file_identity(path)
    if (path.stat().st_nlink != 1 or current["size"] != previous["publication"].get("size")
            or current["mtime_ns"] != previous["publication"].get("mtime_ns")
            or DecodeVerifier.stamp(path) != stamp):
        return False
    with transcode_jobs_lock:
        job = transcode_jobs.get(previous["id"])
        if (not job or not _store or job.get("status") != previous.get("status")
                or (job.get("status") != "worker_done" and not job.get("publication_recheck"))
                or any(job.get(k) != previous.get(k) for k in
                       ("task_id","worker_id","output_sha256","output_path","publication"))
                or DecodeVerifier.stamp(path) != stamp):
            return False
        updated = dict(job, status="worker_done", publication=current, message="转码完成")
        archive.clear_flags(updated)
        for field in ("publication_recheck", "error", "error_code"):
            updated.pop(field, None)
        try:
            _store.save(updated)
        except sqlite3.Error as exc:
            raise OSError("无法保存成品核对记录") from exc
        job.clear()
        job.update(updated)
    return True


def transcode_jobs_payload(limit: int | None = None) -> list[dict[str, Any]]:
    with transcode_jobs_lock:
        jobs = sorted(transcode_jobs.values(), key=lambda item: float(item.get("created_at") or 0), reverse=True)
        if limit:
            jobs = jobs[: max(1, min(500, int(limit)))]
        return json.loads(json.dumps([public_transcode_job(job) for job in jobs], ensure_ascii=False))


def transcode_inventory() -> dict[str, Any]:
    """Report receipt and live child IDs from one instant, without exposing PIDs."""
    with transcode_jobs_lock:
        jobs = transcode_jobs_payload()
        live = [key for key, child in _transcode_processes.items() if child.poll() is None]
        active = {job["id"] for job in jobs if job.get("status") in {"queued", "running", "cancelling"}}
        inventory = {"jobs": jobs, "total": len(jobs), "active": len(active.union(live))}
        if _storage_unavailable:
            inventory["storage"] = {"status": "unavailable", "history_complete": False}
        elif _store and _store.path.parent == settings()[2].absolute():
            inventory["storage"] = dict(_store.health)
        if live:
            inventory["process_job_ids"] = live
        return inventory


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
    global _storage_unavailable
    require_version(payload)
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
    device = worker_id()
    if payload.get("worker_id") and payload["worker_id"] != device:
        raise HTTPException(status_code=409, detail="接收端设备已变更")
    job_id = str(payload.get("job_id") or uuid.uuid4().hex)
    ffmpeg_mode = str(payload.get("ffmpeg_mode") or "").strip().lower()
    if ffmpeg_mode not in {"standard", "custom"}:
        ffmpeg_mode = "custom" if bool(payload.get("ffmpeg_custom_enabled")) else "standard"
    job = {
        "id": job_id,
        "worker_id": device,
        "protocol_version": VERSION,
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
    from .av1_sampling import encoder_profile
    job["encoder_profile"] = encoder_profile(job)
    with transcode_jobs_lock:
        try:
            store = initialize_transcode_jobs()
        except (OSError, sqlite3.Error) as exc:
            _storage_unavailable = True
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
            store.health["write_failed"] = False
        except Exception as exc:
            if isinstance(exc, sqlite3.Error):
                _storage_unavailable = True
            store.health["write_failed"] = True
            raise HTTPException(status_code=503, detail="无法保存转码任务，未启动 FFmpeg") from exc
        for key in removed:
            transcode_jobs.pop(key)
            _last_checkpoint.pop(key, None)
        transcode_jobs[job_id] = job
        _last_checkpoint[job_id] = time.monotonic()
    if start:
        start_transcode_job(job_id, on_local_result)
    return transcode_job_snapshot(job_id)


@lru_cache(maxsize=1)
def _encoder_limit() -> int:
    # Only the local hardware determines this ceiling. Remote settings cannot raise it.
    return max(1, int(worker_safe_concurrency_limits()["transcode"]))


def _drain_locked(limit: int) -> None:
    while _waiting and len(_executing) < limit:
        key = next(iter(_waiting))
        callback = _waiting.pop(key)
        if transcode_jobs.get(key, {}).get("status") != "queued":
            continue
        _executing.add(key)
        try:
            threading.Thread(target=run_transcode_job_background, args=(key, callback), daemon=True).start()
        except RuntimeError as exc:
            _executing.discard(key)
            set_transcode_job(key, status="failed", error=str(exc), message="转码线程启动失败", finished_at=time.time())


def start_transcode_job(job_id: str, on_local_result: LocalResultHandler) -> None:
    limit = _encoder_limit()
    with transcode_jobs_lock:
        job = transcode_jobs.get(job_id)
        if not job or job["status"] != "queued" or job_id in _executing or job_id in _waiting:
            return
        _waiting[job_id] = on_local_result
        if len(_executing) >= limit:
            job["message"] = "接收端转码并发已满，等待执行"
        _drain_locked(limit)


def _monitor_encoder(job_id: str, job: dict[str, Any], process: Any, command: list[str], duration: float,
                     temporary: Path, output_path: Path, data_dir: Path, reservation: SpaceReservation,
                     deadline: float, timeout: int) -> tuple[int, str, float]:
    chunks: queue.Queue[str | None] = queue.Queue()
    if process.stderr:
        threading.Thread(target=read_process_stream, args=(process.stderr, chunks), daemon=True).start()
    stderr_tail = ""
    line_buffer = ""
    next_check = time.monotonic() + 5
    while True:
        if time.monotonic() >= next_check:
            check_space(output_path, data_dir, reservation=reservation, staged=temporary)
            next_check = time.monotonic() + 5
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
    return returncode, stderr_tail, duration


def _retry_without_nvdec(command: list[str], job: dict[str, Any], stderr: str) -> list[str] | None:
    options = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    if job.get("ffmpeg_custom_enabled") or command[4:8] != options:
        return None
    # A change of input properties mid-stream may require filters that cannot accept CUDA frames.
    reason = stderr.lower()
    if not any(text in reason for text in (
        "error reinitializing filters", "failed setup for format cuda", "no device available for decoder",
        "failed to configure output pad", "failed to initialise nvdec", "hardware is lacking required capabilities",
    )):
        return None
    return command[:4] + command[8:]


def run_transcode_job_background(job_id: str, on_local_result: LocalResultHandler) -> None:
    callback_payload: dict[str, Any] = {}
    process = None
    error_code = "transcode_failed"
    reservation = None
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
        data_dir = settings()[2]
        reservation = SpaceReservation(estimate_output_bytes(Path(job["input_path"])))
        check_space(output_path, data_dir, reservation=reservation)
        duration = probe_video_duration(str(job.get("input_path") or ""))
        command = stage_command(
            transcode_ffmpeg_command({**job, "output_path": str(temporary)}), temporary, output_path,
        )
        timeout = int(os.getenv("TRANSCODE_TIMEOUT_SECONDS", "43200"))
        deadline = time.time() + timeout if timeout > 0 else 0
        set_transcode_job(job_id, command=command, duration=duration, estimated_bytes=reservation.estimate, message="ffmpeg 已启动")
        while True:
            # Serialize the last cancellation check with spawning and registering the child.
            with transcode_jobs_lock:
                if transcode_jobs[job_id]["status"] != "running":
                    return
                if os.path.lexists(temporary):
                    raise FileExistsError("转码临时路径已存在，未覆盖")
                process = _launch_ffmpeg(command)
                _transcode_processes[job_id] = process
            returncode, stderr_tail, duration = _monitor_encoder(
                job_id, job, process, command, duration, temporary, output_path, data_dir, reservation, deadline, timeout,
            )
            if transcode_job_snapshot(job_id)["status"] in {"cancelling", "cancelled"}:
                return
            fallback = _retry_without_nvdec(command, job, stderr_tail) if returncode else None
            if not fallback:
                break
            # Only discard the current attempt's private, unpublished scratch file, after FFmpeg has exited.
            if os.path.lexists(temporary):
                if temporary.is_symlink() or not temporary.is_file() or temporary.stat().st_nlink != 1:
                    raise ValueError("临时文件状态异常，无法重试解码")
                temporary.unlink()
            command = fallback
            job = set_transcode_job(job_id, command=command, decode_fallback=True, progress=0, frame=0,
                                    processed_seconds=0, progress_percent=0, fps=0, speed="", stderr_tail="",
                                    message="当前视频不支持显卡解码，改用软件解码，保留原编码设置")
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

            def cancelled() -> bool:
                with transcode_jobs_lock:
                    return transcode_jobs[job_id]["status"] != "running"

            digest = output_digest(temporary, cancelled)
            check_space(output_path, data_dir, reservation=reservation, finished=True)
            error_code = "publish_failed"
            with transcode_jobs_lock:
                if transcode_jobs[job_id]["status"] != "running":
                    return
                # Commit proof before the no-replace operation. A restart between the two
                # commits can then distinguish our verified file from an unrelated one.
                set_transcode_job(job_id, publication=identity, output_sha256=digest)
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
                "output_sha256": digest,
            }
    except Exception as exc:
        if process is not None and process.poll() is None:
            try:
                _stop_process(process)
            except (OSError, subprocess.TimeoutExpired):
                # Never free capacity while a child can still write to the staged file.
                logging.getLogger(__name__).exception("等待 FFmpeg 退出 %s", job_id)
                process.wait()
        try:
            if isinstance(exc, StorageError):
                error_code = exc.code
            elif isinstance(exc, FileExistsError):
                error_code = "output_conflict"
            job = set_transcode_job(job_id, status="failed", error_code=error_code,
                                    error=str(exc), message=str(exc), finished_at=time.time())
        except Exception:
            job = {"callback_url": ""}
        callback_payload = {"status": "failed", "job_id": job_id, "error": str(exc)}
    finally:
        if reservation:
            reservation.release()
        with transcode_jobs_lock:
            if process is not None and _transcode_processes.get(job_id) is process and process.poll() is not None:
                _transcode_processes.pop(job_id, None)
            if job_id in _executing:
                _executing.remove(job_id)
                _drain_locked(_encoder_limit())
    if job.get("status") in {"cancelling", "cancelled"}:
        return
    callback_payload.update(protocol_version=VERSION, worker_id=job.get("worker_id", ""), task_id=job.get("task_id", ""))
    if callback_payload["status"] == "failed":
        callback_payload.update(temporary_path=job.get("temporary_path", ""), error_code=job.get("error_code", ""))
    callback_url = str((job or {}).get("callback_url") or "")
    if callback_url:
        try:
            with httpx.Client(timeout=httpx.Timeout(60, read=1800), follow_redirects=True) as client:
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
