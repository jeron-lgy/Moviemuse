"""Prepare local or remote processing and collect subtitle job status."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from ...shared.ffmpeg import build_ffmpeg_preview, normalize_transcode_settings_payload
from ...shared.jobs import job_payload
from ...shared.runtime import frontend_api_token
from ..dependencies import ComputeGateway, ControllerServices
from ..path_mapping import rewrite_proxy_path
from ..postprocess_service import PostprocessService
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
) -> dict[str, Any]:
    task_id = str(task.get("id") or "")
    transitioned = (
        str(task.get("status") or "") != "waiting_worker"
        or bool(task.get("error_code"))
        or bool(task.get("error_message"))
    )
    updated = task
    if transitioned:
        updated = post.update_task(
            task_id,
            status="waiting_worker",
            error_code="",
            error_message="",
        ) or task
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

    def worker_is_offline(self) -> bool:
        try:
            status = self.compute.status()
            return not bool(status.get("online") or status.get("status") == "ok")
        except Exception:
            return True

    def dispatch_postprocess_task(self, task: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        task_id = str(task.get("id") or "")
        input_path = str(task.get("input_path") or "").strip()
        if not input_path:
            raise RuntimeError("任务缺少输入文件，不能派发到算力端")
        if bool(settings_payload.get("auto_transcode_enabled")):
            transcode_settings = normalize_transcode_settings_payload({
                **settings_payload,
                "target_codec": task.get("target_codec") or settings_payload.get("target_codec"),
            })
            output_path = str(task.get("output_path") or self.media_products.avoid_output_conflict(build_postprocess_output_path(task, settings_payload), task_id))
            remote_worker = bool(self.compute.backend_url())
            callback_url = self.compute.callback_url(task_id) if remote_worker else ""
            payload = {
                "task_id": task_id,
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
                "callback_token": frontend_api_token() if remote_worker else "",
            }
            if remote_worker:
                output_preparation = prepare_remote_output_path(output_path)
                payload["output_preparation"] = output_preparation
                result = self.compute.post("/api/transcode/jobs", payload, timeout=60)
            else:
                payload["job_id"] = uuid.uuid4().hex
                result = self.compute.create_transcode(payload, start=False)
            worker_job_id = str(result.get("job_id") or result.get("id") or "")
            post.update_task(
                task_id,
                status="sent_to_worker",
                output_path=output_path,
                error_code="",
                error_message="",
                data={"worker_job_id": worker_job_id, "worker_payload": payload, "worker_result": result},
            )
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
            result = self.compute.submit_subtitle(input_path)
            subtitle_job_id = str(result.get("id") or result.get("job_id") or "")
            post.update_task(
                task_id,
                status="subtitle_processing",
                output_path=output_path,
                error_code="",
                error_message="",
                data={"subtitle_job_id": subtitle_job_id, "subtitle_result": result, "planned_output_path": output_path},
            )
            post.add_event(task_id, "info", "subtitle_processing", "字幕任务已派发到算力端", {
                "subtitle_job_id": subtitle_job_id,
                "input_path": input_path,
                "planned_output_path": output_path,
            })
            return {"task_id": task_id, "status": "subtitle_processing", "subtitle_job_id": subtitle_job_id}

        post.update_task(task_id, status="version_validating", error_code="", error_message="")
        post.add_event(task_id, "info", "version_validating", "自动转码和自动字幕均未开启，开始本地托管成品校验", {
            "input_path": input_path,
        })
        return self.validate_and_activate_postprocess_task(task_id, output_path=input_path)

    def submit_postprocess_subtitle_task(self, task: dict[str, Any], video_path: str) -> dict[str, Any]:
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        if not video_path:
            raise RuntimeError("缺少字幕处理视频路径")
        result = self.compute.submit_subtitle(video_path)
        subtitle_job_id = str(result.get("id") or result.get("job_id") or "")
        post.update_task(
            task_id,
            status="subtitle_processing",
            output_path=video_path,
            error_code="",
            error_message="",
            data={"subtitle_job_id": subtitle_job_id, "subtitle_result": result},
        )
        post.add_event(task_id, "info", "subtitle_processing", "字幕任务已派发到算力端", {
            "subtitle_job_id": subtitle_job_id,
            "video_path": video_path,
        })
        return {"task_id": task_id, "status": "subtitle_processing", "subtitle_job_id": subtitle_job_id}

    def subtitle_job_status(self, job_id: str) -> dict[str, Any] | None:
        if not job_id:
            return None
        if self.compute.backend_url():
            payload = self.compute.get(f"/api/subtitle/jobs/{job_id}")
            if isinstance(payload.get("job"), dict):
                return payload["job"]
            return payload
        job = self.compute.subtitles().get_job(job_id)
        return job_payload(job) if job else None
