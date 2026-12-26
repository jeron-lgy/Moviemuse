"""Prepare local or remote processing and collect subtitle job status."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from fastapi import HTTPException

from ...shared.compute_protocol import incompatibility, negotiate, valid_version
from ...shared.ffmpeg import build_ffmpeg_preview, normalize_transcode_settings_payload
from ...shared.jobs import job_payload
from ...shared.runtime import worker_id
from ...shared.transcode_output import file_identity
from ..dependencies import ComputeGateway, ControllerServices
from ..path_mapping import rewrite_proxy_path
from ..postprocess_service import PostprocessService, queue_resume_time
from ..worker_binding import binding
from ..worker_results import guarded_activation, worker_failure_code, worker_online
from . import repairs
from .identity import require_review
from .media import (
    MediaProducts,
    build_postprocess_original_output_path,
    build_postprocess_output_path,
    prepare_remote_output_path,
)


def compact_worker_status(worker_status: dict[str, Any]) -> tuple[dict[str, Any], str]:
    jobs = worker_status.get("jobs") if isinstance(worker_status.get("jobs"), dict) else {}
    summary = {
        "status": str(worker_status.get("status") or "offline"),
        "online": bool(worker_status.get("online")),
        "mode": str(worker_status.get("mode") or ""),
        "backend_url": str(worker_status.get("backend_url") or ""),
        "error": str(worker_status.get("error") or "")[:500],
        "jobs": {
            "total": int(jobs.get("total") or 0),
            "active": int(jobs.get("active") or 0),
            "cached": bool(jobs.get("cached")),
        },
    }
    fingerprint_source = {
        "status": summary["status"],
        "online": summary["online"],
        "mode": summary["mode"],
        "backend_url": summary["backend_url"],
        "error": summary["error"],
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_source, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return summary, fingerprint


def record_worker_offline(
    post: PostprocessService,
    task: dict[str, Any],
    worker_status: dict[str, Any],
    message: str,
) -> dict[str, Any] | None:
    task_id = str(task.get("id") or "")
    if worker_status.get("compute_enabled") is False and worker_online(worker_status):
        message = "算力端已暂停接单，任务保留在等待队列"
    message = incompatibility(worker_status) or message
    transitioned = (
        str(task.get("status") or "") != "waiting_worker"
        or bool(task.get("error_code"))
        or bool(task.get("error_message"))
    )
    updated = task
    if transitioned:
        updated = post.update_task(
            task_id,
            expected_status=task["status"],
            expected_updated_at=task.get("updated_at"),
            status="waiting_worker",
            error_code="",
            error_message="",
        )
        if not updated:
            return None
    summary, fingerprint = compact_worker_status(worker_status)
    heartbeat_seconds = max(
        300,
        int(os.getenv("WORKER_OFFLINE_EVENT_HEARTBEAT_SECONDS", str(6 * 60 * 60))),
    )
    post.add_event_if_due(
        task_id,
        "info",
        "worker_offline",
        message,
        {
            "event_kind": "transition" if transitioned else "heartbeat",
            "worker": summary,
        },
        min_interval_seconds=0 if transitioned else heartbeat_seconds,
        fingerprint=fingerprint,
    )
    return updated


@dataclass(frozen=True)
class TaskDispatch:
    services: ControllerServices
    compute: ComputeGateway
    media_products: MediaProducts
    validate_and_activate_postprocess_task: Callable[..., dict[str, Any]]
    start_queued_recognition: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def worker_is_offline(self) -> bool:
        try:
            status = self.compute.status()
            return not worker_online(status)
        except Exception:
            return True

    def dispatch_postprocess_task(self, task: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        task_id = str(task.get("id") or "")
        input_path = str(task.get("input_path") or "").strip()
        if not input_path:
            raise RuntimeError("任务缺少输入文件，不能派发到算力端")
        if queue_resume_time(task):
            original = task["data"].get("resume_input")
            try:
                unchanged = bool(original) and file_identity(Path(input_path)) == original
            except (OSError, ValueError):
                unchanged = False
            version = post.active_version(task["av_id"])
            existing = task["data"].get("queue_subtitle_target")
            if existing and unchanged and repairs.target_matches(task, version):
                video = Path(task["output_path"])
                if (self.start_queued_recognition and settings_payload.get("auto_subtitle_enabled")
                        and task.get("needs_subtitle") and video != Path(input_path)
                        and not any(os.path.lexists(video.with_suffix(ext)) for ext in (".zh-CN.srt", ".zh-CN.vtt"))):
                    return {"task_id": task_id, **self.start_queued_recognition(task)}
            if not unchanged or version or existing:
                reason = "恢复任务后源文件发生变化" if not unchanged else "同号成品已经入库"
                if existing and unchanged:
                    reason = "已入库视频或字幕状态发生变化，未覆盖现有文件"
                held = post.update_task(task_id, expected_status=task["status"], expected_updated_at=task["updated_at"],
                                        status="conflict", error_code="resume_conflict", error_message=reason)
                if held:
                    post.add_event(task_id, "warning", "resume_conflict", reason)
                return {"task_id": task_id, "status": "conflict" if held else "skipped", "reason": reason}
        pending = (task.get("data") or {}).get("pending_subtitle_for")
        if pending:
            data = task["data"]
            if pending != data.get("worker_job_id") or not (data.get("worker_done") or {}).get("output_sha256"):
                return require_review(post, task, ValueError("待补字幕的转码回执缺失或已改变"))
            # Revalidate the original receipt and the complete file before submitting any subtitles.
            return guarded_activation(post, self.validate_and_activate_postprocess_task, task_id,
                                      output_path=task["output_path"])
        if bool(settings_payload.get("auto_transcode_enabled")):
            transcode_settings = normalize_transcode_settings_payload({
                **settings_payload,
                "target_codec": task.get("target_codec") or settings_payload.get("target_codec"),
            })
            planned = str(task.get("output_path") or build_postprocess_output_path(task, settings_payload))
            output_path = self.media_products.avoid_output_conflict(planned, task_id)
            record = (task.get("data") or {}).get("instant_play") or {}
            if record.get("owner"):
                if planned != output_path or record["source"] != input_path:
                    raise ValueError("标准库任务路径冲突")
                from .standard import ROOT
                expected = ROOT / "processing" / "transcode" / record["run"] / Path(record["path"]).name
                if Path(planned) != expected or expected.resolve() != expected:
                    raise ValueError("标准库输出目录不匹配")
            endpoint = self.compute.backend_url()
            remote_worker = bool(endpoint)
            status = self.compute.status() if remote_worker else {"worker_id": worker_id()}
            protocol = negotiate(status, "transcode_cancel") if isinstance(status, dict) else {}
            if remote_worker and isinstance(status, dict) and not worker_online(status):
                raise RuntimeError("算力端离线，无法核对设备身份")
            owner = binding(endpoint, status)
            try:
                source_identity = file_identity(Path(input_path))
            except (FileNotFoundError, ValueError):
                source_identity = {}
            if owner["worker_id"] and remote_worker and not source_identity:
                raise RuntimeError("派发前无法确认源文件身份")
            callback_url = self.compute.callback_url(task_id) if remote_worker else ""
            payload = {
                **protocol,
                "task_id": task_id,
                "job_id": uuid.uuid4().hex,
                "av_id": task.get("av_id", ""),
                "input_path": rewrite_proxy_path(input_path) if remote_worker else input_path,
                "output_path": rewrite_proxy_path(output_path) if remote_worker else output_path,
                "console_input_path": input_path,
                "console_output_path": output_path,
                "target_codec": transcode_settings.get("target_codec"),
                "target_encoder": transcode_settings.get("target_encoder"),
                "crf": transcode_settings.get("crf"),
                "preset": transcode_settings.get("preset"),
                "preset_flag": transcode_settings.get("preset_flag"),
                "ffmpeg_mode": transcode_settings.get("ffmpeg_mode"),
                "ffmpeg_standard_enabled": transcode_settings.get("ffmpeg_standard_enabled"),
                "ffmpeg_custom_enabled": transcode_settings.get("ffmpeg_custom_enabled"),
                "ffmpeg_custom_template": transcode_settings.get("ffmpeg_custom_template"),
                "ffmpeg_standard_command": build_ffmpeg_preview(transcode_settings),
                "callback_url": callback_url,
                "callback_token": secrets.token_urlsafe(32) if remote_worker else "",
            }
            if owner["worker_id"]:
                payload["worker_id"] = owner["worker_id"]
            if remote_worker:
                output_preparation = prepare_remote_output_path(output_path)
                payload["output_preparation"] = output_preparation
            # Persist the attempt before sending. A callback can beat the HTTP response.
            saved_payload = {k: v for k, v in payload.items() if k != "callback_token"}
            pending = post.update_task(
                task_id, expected_status=task["status"], expected_updated_at=task.get("updated_at"),
                output_path=output_path, data={"worker_job_id": payload["job_id"], "worker_payload": saved_payload,
                                               "callback_token_hash": hashlib.sha256(payload["callback_token"].encode()).hexdigest() if remote_worker else "",
                                               **owner, "worker_protocol": protocol.get("protocol_version"),
                                               "source_identity": source_identity, "worker_cancel_confirmed": False},
            )
            if not pending:
                return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
            if remote_worker:
                try:
                    if self.compute.backend_url() != endpoint:
                        raise HTTPException(status_code=409, detail="接收端已切换，未派发")
                    result = self.compute.post("/api/transcode/jobs", payload, timeout=60)
                    if owner["worker_id"] and (result.get("worker_id") != owner["worker_id"]
                                               or result.get("job_id") != payload["job_id"]
                                               or not valid_version(result, protocol.get("protocol_version"))):
                        raise HTTPException(status_code=502, detail="无法确认原接收端回执")
                except HTTPException as exc:
                    if exc.status_code not in {502, 504}:
                        raise
                    # The worker may already be encoding. Reconcile before allowing any resend.
                    message = "派发回执中断，等待核对算力端任务"
                    if not post.update_task(task_id, expected_status=task["status"], expected_updated_at=pending["updated_at"],
                                            status="sent_to_worker", error_code="worker_ack_pending", error_message=message):
                        return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
                    post.add_event(task_id, "warning", "worker_ack_pending", message, {"worker_job_id": payload["job_id"]})
                    return {"task_id": task_id, "status": "sent_to_worker", "worker_job_id": payload["job_id"], "reason": "worker_ack_pending"}
            else:
                result = self.compute.create_transcode(payload, start=False)
            worker_job_id = str(result.get("job_id") or result.get("id") or "")
            # The worker can reject a disk reservation before the POST returns.
            # A matching failure is terminal even if the callback was lost.
            if remote_worker and result.get("status") == "failed" and worker_job_id == payload["job_id"]:
                failure = result.get("job") if isinstance(result.get("job"), dict) else result
                message = str(failure.get("error") or failure.get("message") or "转码执行失败")
                code = worker_failure_code(failure)
                if not post.update_task(task_id, expected_status=task["status"], expected_updated_at=pending["updated_at"],
                                        status="failed", error_code=code, error_message=message):
                    return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
                post.add_event(task_id, "error", code, message, {"worker_job_id": worker_job_id})
                return {"task_id": task_id, "status": "failed", "error": message, "reason": code}
            if not worker_job_id or result.get("status") in {"error", "failed"}:
                raise RuntimeError(result.get("error") or result.get("message") or "算力端未确认转码任务")
            updated = post.update_task(
                task_id,
                expected_status=task["status"],
                expected_updated_at=pending["updated_at"],
                status="sent_to_worker",
                output_path=output_path,
                error_code="",
                error_message="",
                data={"worker_job_id": worker_job_id, "worker_payload": saved_payload,
                      "worker_result": {k: v for k, v in result.items() if k != "job" and k != "callback_token"}},
            )
            if not updated:
                return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
            post.add_event(task_id, "info", "sent_to_worker", "转码任务已派发到算力端", {
                "worker_job_id": worker_job_id,
                "input_path": input_path,
                "output_path": output_path,
                "target_codec": transcode_settings.get("target_codec"),
                "target_encoder": transcode_settings.get("target_encoder"),
            })
            if not remote_worker:
                self.compute.start_transcode(worker_job_id)
            return {"task_id": task_id, "status": "sent_to_worker", "worker_job_id": worker_job_id}

        if bool(settings_payload.get("auto_subtitle_enabled")) and bool(task.get("needs_subtitle")):
            output_path = str(task.get("output_path") or self.media_products.avoid_output_conflict(build_postprocess_original_output_path(task, settings_payload, input_path), task_id))
            subtitle_url = self.compute.backend_url()
            result = self.compute.submit_subtitle(input_path)
            subtitle_job_id = str(result.get("id") or result.get("job_id") or "")
            if not subtitle_job_id or result.get("status") in {"error", "failed"}:
                raise RuntimeError(result.get("error") or result.get("message") or "算力端未确认字幕任务")
            updated = post.update_task(
                task_id,
                expected_status=task["status"],
                expected_updated_at=task.get("updated_at"),
                status="subtitle_processing",
                output_path=output_path,
                error_code="",
                error_message="",
                data={**binding(subtitle_url, result, subtitle=True), "subtitle_job_id": subtitle_job_id,
                      "subtitle_result": result, "planned_output_path": output_path},
            )
            if not updated:
                return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
            post.add_event(task_id, "info", "subtitle_processing", "字幕任务已派发到算力端", {
                "subtitle_job_id": subtitle_job_id,
                "input_path": input_path,
                "planned_output_path": output_path,
            })
            return {"task_id": task_id, "status": "subtitle_processing", "subtitle_job_id": subtitle_job_id}

        if not post.claim_task_status(task_id, {task["status"]}, "version_validating"):
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
        post.add_event(task_id, "info", "version_validating", "自动转码和自动字幕均未开启，开始本地托管成品校验", {
            "input_path": input_path,
        })
        return guarded_activation(post, self.validate_and_activate_postprocess_task, task_id, output_path=input_path)

    def submit_postprocess_subtitle_task(self, task: dict[str, Any], video_path: str) -> dict[str, Any]:
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        if not video_path:
            raise RuntimeError("缺少字幕处理视频路径")
        subtitle_url = self.compute.backend_url()
        result = self.compute.submit_subtitle(video_path)
        subtitle_job_id = str(result.get("id") or result.get("job_id") or "")
        if not subtitle_job_id:
            raise RuntimeError(result.get("error") or result.get("message") or "算力端未确认字幕任务")
        updated = post.update_task(
            task_id,
            expected_status="transcode_done",
            status="subtitle_processing",
            output_path=video_path,
            error_code="",
            error_message="",
            data={**binding(subtitle_url, result, subtitle=True), "subtitle_job_id": subtitle_job_id,
                  "subtitle_result": result, "worker_sync": {}},
        )
        if not updated:
            return {"task_id": task_id, "status": "skipped", "reason": "status_changed"}
        post.add_event(task_id, "info", "subtitle_processing", "字幕任务已派发到算力端", {
            "subtitle_job_id": subtitle_job_id,
            "video_path": video_path,
        })
        return {"task_id": task_id, "status": "subtitle_processing", "subtitle_job_id": subtitle_job_id}

    def subtitle_job_status(self, job_id: str, device: str = "") -> dict[str, Any] | None:
        if not job_id:
            return None
        if self.compute.backend_url():
            query = "?" + urlencode({"expected_worker_id": device}) if device else ""
            payload = self.compute.get(f"/api/subtitle/jobs/{job_id}{query}")
            if device and payload.get("worker_id") != device:
                raise ValueError("字幕任务接收端设备不匹配")
            if isinstance(payload.get("job"), dict):
                return payload["job"]
            return payload
        job = self.compute.subtitles().get_job(job_id)
        return job_payload(job) if job else None
