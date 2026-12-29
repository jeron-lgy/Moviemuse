"""Compute settings and transcode endpoints used for local and remote execution."""

from __future__ import annotations

import time
from contextlib import nullcontext
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request

from .access import require_subtitle_token
from .compute_protocol import VERSION, require_version
from .compute_settings import (
    compute_settings_payload,
    local_model_dirs,
    redact_secret_settings,
    translation_backend_options,
)
from .ffmpeg import build_ffmpeg_preview, normalize_transcode_settings_payload
from .runtime import compute_node_only, settings, worker_id
from .subtitle_service import SubtitleService, load_compute_config, load_subtitle_settings
from .transcode import (
    cancel_transcode_job, manage_transcode_artifact, public_transcode_job, transcode_inventory,
    transcode_job_snapshot, transcode_storage_report, reconfirm_publication,
)


def _check_device(payload: dict[str, Any]) -> str:
    require_version(payload)
    current = worker_id()
    if payload.get("worker_id") and current != payload["worker_id"]:
        raise HTTPException(status_code=409, detail="接收端设备已变更，请重新核对")
    return current


def register_compute_routes(
    app: FastAPI,
    *,
    get_subtitle_service: Callable[[], SubtitleService],
    save_local_compute_settings: Callable[[dict[str, Any]], dict[str, object]],
    update_transcode_settings: Callable[[dict[str, Any]], dict[str, Any]],
    create_transcode_job: Callable[[dict[str, Any]], dict[str, Any]],
    require_worker_compute_enabled: Callable[[], None],
    enabled_section: Callable = nullcontext,
) -> None:
    @app.get("/api/compute/settings", dependencies=[Depends(require_subtitle_token)])
    def api_get_compute_settings() -> dict[str, object]:
        service = get_subtitle_service()
        _, _, data_dir = settings()
        return {
            "status": "ok",
            "settings": redact_secret_settings(compute_settings_payload(service.settings, load_compute_config(data_dir))),
            "translation_backends": translation_backend_options(service.settings),
            "local_models": local_model_dirs(service.settings.model_dir),
        }

    @app.post("/api/compute/settings", dependencies=[Depends(require_subtitle_token)])
    async def api_save_compute_settings(request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="设置内容格式不正确")
        if compute_node_only():
            payload["controller_synced_at"] = time.time()
        try:
            result = save_local_compute_settings(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        service = get_subtitle_service()
        _, _, data_dir = settings()
        return {
            **result,
            "settings": redact_secret_settings(compute_settings_payload(service.settings, load_compute_config(data_dir))),
        }

    @app.get("/api/transcode/storage", dependencies=[Depends(require_subtitle_token)])
    def api_storage_report() -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="请从任务中心访问")
        return {**transcode_storage_report(), "worker_id": worker_id(), "protocol_version": VERSION}

    @app.post("/api/transcode/storage", dependencies=[Depends(require_subtitle_token)])
    def api_storage_action(payload: dict[str, Any]) -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="请从任务中心访问")
        _check_device(payload)
        return manage_transcode_artifact(payload)

    @app.get("/api/transcode/jobs", dependencies=[Depends(require_subtitle_token)])
    def api_list_transcode_jobs(limit: int = 100) -> dict[str, object]:
        inventory = {**transcode_inventory(), "worker_id": worker_id(), "protocol_version": VERSION}
        if limit:
            inventory["jobs"] = inventory["jobs"][:max(1, min(500, limit))]
        return inventory

    @app.post("/api/transcode/settings", dependencies=[Depends(require_subtitle_token)])
    async def api_save_transcode_worker_settings(request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="转码算力端设置格式不正确")
        payload = normalize_transcode_settings_payload(payload)
        # Workers receive the full encoding configuration with each job.
        # A settings preview must not initialize a controller database there.
        if compute_node_only():
            settings_payload = {
                key: payload[key] for key in (
                    "target_codec", "target_encoder", "crf", "preset", "preset_flag", "ffmpeg_mode",
                    "ffmpeg_standard_enabled", "ffmpeg_custom_enabled", "ffmpeg_custom_template",
                    "ffmpeg_standard_command",
                ) if key in payload
            }
        else:
            settings_payload = update_transcode_settings(payload)
        return {
            "status": "ok",
            "settings": settings_payload,
            "ffmpeg_standard_command": build_ffmpeg_preview(settings_payload),
        }

    @app.post(
        "/api/transcode/jobs",
        dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
    )
    async def api_create_transcode_job(request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="转码任务格式不正确")
        device = _check_device(payload)
        job = create_transcode_job(payload)
        return {"status": job.get("status", "queued"), "job_id": job["id"], "worker_id": device, "protocol_version": VERSION, "job": public_transcode_job(job)}

    @app.get("/api/transcode/jobs/{job_id}", dependencies=[Depends(require_subtitle_token)])
    def api_get_transcode_job(job_id: str) -> dict[str, object]:
        return {"job": public_transcode_job(transcode_job_snapshot(job_id))}

    @app.post("/api/transcode/jobs/{job_id}/verify-av1",
              dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)])
    def api_verify_av1(job_id: str, payload: dict[str, Any]) -> dict[str, object]:
        from .av1_validation import verifier
        if not compute_node_only():
            raise HTTPException(404, "请通过算力端验收")
        device = _check_device(payload)
        roots = load_subtitle_settings(settings()[2]).allowed_media_dirs
        return verifier.request(transcode_job_snapshot(job_id), payload, device, roots,
                                reconfirm=reconfirm_publication)

    @app.post("/api/transcode/jobs/{job_id}/library-handoff",
              dependencies=[Depends(require_subtitle_token)])
    def api_library_handoff(job_id: str, payload: dict[str, Any]) -> dict[str, object]:
        from .transcode import accept_library_receipt
        device = _check_device(payload)
        if not compute_node_only() or payload.get("worker_id") != device or not device:
            raise HTTPException(409, "请核对原算力端设备")
        with enabled_section():
            require_worker_compute_enabled()
            return {"receipt": accept_library_receipt(job_id, payload), "protocol_version": VERSION,
                    "worker_id": device}

    @app.post("/api/transcode/jobs/{job_id}/cancel", dependencies=[Depends(require_subtitle_token)])
    def api_cancel_transcode_job(job_id: str, payload: dict[str, Any]) -> dict[str, object]:
        device = _check_device(payload)
        return {**cancel_transcode_job(job_id, str(payload.get("task_id") or "")), "worker_id": device, "protocol_version": VERSION}
