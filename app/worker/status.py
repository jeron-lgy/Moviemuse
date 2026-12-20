"""Windows client activity, local readiness and discovery responses."""

from __future__ import annotations

import os
import platform
import time
from pathlib import Path
from typing import Any

from ..shared.compute_settings import (
    compute_settings_payload,
    redact_secret_settings,
    translation_backend_options,
)
from ..shared.jobs import job_payload
from ..shared.metrics import (
    cpu_usage_percent,
    gpu_summary,
    memory_summary,
    worker_safe_concurrency_limits,
)
from ..shared.runtime import PROCESS_STARTED_AT, settings
from ..shared.subtitle_service import SubtitleJob, SubtitleService, load_compute_config
from ..shared.transcode import transcode_jobs_payload
from .pairing import worker_pairing_payload
from .runtime import (
    get_worker_gpu_runtime_service,
    get_worker_model_service,
    get_worker_software_update_service,
    worker_build_version,
    worker_readiness_service,
    worker_runtime_control,
)
from .worker_service import whisper_model_recommendation


def build_activity_items(subtitle_jobs: list[SubtitleJob], transcode_items_raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    subtitle_items: list[dict[str, Any]] = []
    for job in subtitle_jobs:
        raw = job_payload(job)
        status = str(raw.get("status") or "queued")
        translation_stage = status == "translating" or str(raw.get("failure_stage") or "") == "translation"
        task_type = "translation" if translation_stage else "whisper"
        backend = str(raw.get("translate_backend") or "").lower()
        translation_label = {
            "deepseek": "DeepSeek 翻译",
            "openai": "OpenAI 翻译",
            "ollama": "Ollama 翻译",
            "deepl": "DeepL 翻译",
            "google": "Google 翻译",
        }.get(backend, "字幕翻译")
        progress = round(float(raw.get("progress") or 0) * 100, 1)
        if raw.get("partial_success") and progress >= 100:
            progress = 86.0
        subtitle_items.append({
            "id": raw.get("id"),
            "name": Path(str(raw.get("video_path") or "未命名任务")).name,
            "path": raw.get("video_path") or "",
            "type": task_type,
            "type_label": translation_label if task_type == "translation" else "Whisper 识别",
            "model": raw.get("translate_backend") if task_type == "translation" else raw.get("model"),
            "status": status,
            "progress": progress,
            "message": raw.get("message") or "",
            "error": raw.get("error") or "",
            "failure_stage": raw.get("failure_stage") or "",
            "partial_success": bool(raw.get("partial_success")),
            "status_label": "识别完成 · 翻译失败" if raw.get("partial_success") else "",
            "retry_hint": "请在 MovieMuse 控制端重试；将复用原文字幕，仅重新翻译。" if raw.get("partial_success") else "",
            "created_at": raw.get("created_at"),
            "started_at": raw.get("started_at"),
            "finished_at": raw.get("finished_at"),
            "updated_at": raw.get("updated_at"),
            "stage": raw.get("message") or status,
        })
    transcode_items: list[dict[str, Any]] = []
    for raw in transcode_items_raw:
        status = str(raw.get("status") or "queued")
        error = str(raw.get("error") or "")
        if not error and status in {"failed", "error"}:
            error = str(raw.get("stderr_tail") or "")
        transcode_items.append({
            "id": raw.get("id"),
            "name": Path(str(raw.get("input_path") or raw.get("video_path") or "未命名任务")).name,
            "path": raw.get("input_path") or raw.get("video_path") or "",
            "type": "transcode",
            "type_label": "AV1 转码",
            "model": raw.get("target_codec") or "AV1",
            "status": status,
            "progress": float(raw.get("progress_percent") or float(raw.get("progress") or 0) * 100),
            "message": raw.get("message") or "",
            "error": error,
            "created_at": raw.get("created_at"),
            "started_at": raw.get("started_at"),
            "finished_at": raw.get("finished_at"),
            "updated_at": raw.get("updated_at"),
            "stage": raw.get("message") or raw.get("status") or "",
        })
    return sorted(subtitle_items + transcode_items, key=lambda item: float(item.get("updated_at") or item.get("created_at") or 0), reverse=True)


def worker_console_payload(service: SubtitleService) -> dict[str, Any]:
    model_service = get_worker_model_service()
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    memory = memory_summary()
    gpus = gpu_summary()
    gpu_runtime = get_worker_gpu_runtime_service().status()
    model_recommendation = whisper_model_recommendation(gpus)
    safe_limits = worker_safe_concurrency_limits(gpus)
    activities = build_activity_items(service.list_jobs(limit=200), transcode_jobs_payload())
    now = time.time()
    active_states = {"queued", "running", "translating", "cancelling"}
    completed_states = {"completed", "done", "success"}
    failed_states = {"failed", "error", "cancelled"}
    return {
        "status": "ok",
        "online": True,
        **worker_runtime_control.snapshot(),
        "hostname": platform.node() or "Windows Worker",
        "updated_at": now,
        "controller_synced_at": float(config.get("controller_synced_at") or 0),
        "uptime_seconds": max(0, now - PROCESS_STARTED_AT),
        "build_version": worker_build_version(),
        "hardware": {
            "cpu": platform.processor() or platform.machine() or "未知 CPU",
            "cpu_count": os.cpu_count() or 0,
            "cpu_usage_percent": cpu_usage_percent(),
            "memory": memory,
            "gpus": gpus,
        },
        "model_recommendation": model_recommendation,
        "gpu_runtime": gpu_runtime,
        "software_update": get_worker_software_update_service().status(),
        "readiness": worker_readiness_service.snapshot(),
        "storage": model_service.storage(),
        "effective_config": {
            "model": service.settings.default_model,
            "subtitle_workers": service.settings.max_workers,
            "translation_workers": service.settings.translation_max_workers,
            "transcode_workers": safe_limits["transcode"],
            "device": service.settings.device,
            "compute_type": service.settings.compute_type,
            "requested": {
                "subtitle_workers": int(config.get("controller_requested_subtitle_max_workers") or service.settings.max_workers),
                "translation_workers": int(config.get("controller_requested_translation_max_workers") or service.settings.translation_max_workers),
            },
            "safe_limits": safe_limits,
            "source": "controller",
        },
        "activities": activities,
        "counts": {
            "running": sum(1 for item in activities if item["status"] in {"running", "translating", "cancelling"}),
            "waiting": sum(1 for item in activities if item["status"] == "queued"),
            "completed_today": sum(1 for item in activities if item["status"] in completed_states and float(item.get("finished_at") or 0) >= now - 86400),
            "failed_today": sum(1 for item in activities if item["status"] in failed_states and float(item.get("finished_at") or item.get("updated_at") or 0) >= now - 86400),
            "active": sum(1 for item in activities if item["status"] in active_states),
        },
        "last_error": next(
            (
                item["error"]
                for item in activities
                if item.get("status") in {"failed", "error"} and item.get("error")
            ),
            "",
        ),
    }


def scan_worker_readiness(service: SubtitleService) -> dict[str, Any]:
    model_service = get_worker_model_service()
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    gpus = gpu_summary()
    gpu_runtime = get_worker_gpu_runtime_service().status()
    recommendation = whisper_model_recommendation(gpus)
    models = model_service.models(service.settings.default_model)
    return worker_readiness_service.scan(
        settings=service.settings,
        compute_enabled=bool(worker_runtime_control.snapshot().get("compute_enabled")),
        controller_synced_at=float(config.get("controller_synced_at") or 0),
        gpus=gpus,
        gpu_runtime=gpu_runtime,
        models=models,
        recommended_model=str(recommendation.get("recommended_label") or recommendation.get("recommended_model") or ""),
        ffmpeg_bin=os.getenv("FFMPEG_BIN", "ffmpeg"),
    )


def worker_discovery_payload() -> dict[str, Any]:
    gpus = gpu_summary()
    recommendation = whisper_model_recommendation(gpus)
    readiness = worker_readiness_service.snapshot()
    pairing = worker_pairing_payload(include_code=False)
    return {
        "service": "moviemuse-worker",
        "hostname": platform.node() or "Windows Worker",
        "port": int(os.getenv("PORT", "18181")),
        "build_version": worker_build_version(),
        "gpu": (gpus or [{}])[0],
        "recommended_model": recommendation.get("recommended_model"),
        "readiness": {
            "status": readiness.get("status"),
            "ready": bool(readiness.get("ready")),
            "summary": readiness.get("summary"),
        },
        "pairing_required": not bool(pairing.get("paired")),
    }


def build_node_status(service: SubtitleService) -> dict[str, object]:
    model_service = get_worker_model_service()
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    compute_settings = compute_settings_payload(service.settings, config)
    jobs = [job_payload(job) for job in service.list_jobs()]
    active_jobs = [job for job in jobs if job.get("status") in {"queued", "running", "translating"}]
    all_transcode_items = transcode_jobs_payload()
    transcode_items = all_transcode_items[:10]
    active_transcode = [job for job in all_transcode_items if job.get("status") in {"queued", "running", "cancelling"}]
    gpus = gpu_summary()
    safe_limits = worker_safe_concurrency_limits(gpus)
    return {
        "status": "ok",
        "online": True,
        **worker_runtime_control.snapshot(),
        "mode": "local",
        "isolated_subtitle_repair": True,
        "settings": redact_secret_settings({
            **compute_settings,
            "default_model": service.settings.default_model,
            "model_dir": str(service.settings.model_dir) if service.settings.model_dir else "",
            "device": service.settings.device,
            "compute_type": service.settings.compute_type,
            "max_workers": service.settings.max_workers,
            "default_output_dir": str(service.settings.default_output_dir) if service.settings.default_output_dir else "",
            "translation_backends": translation_backend_options(service.settings),
            "local_models": [
                {"name": item["id"], "size": item.get("actual_size_bytes") or item.get("size_bytes") or 0}
                for item in model_service.models(service.settings.default_model)
                if item.get("installed") and item.get("verified")
            ],
        }),
        "hardware": {
            "cpu": platform.processor() or platform.machine() or "未知 CPU",
            "cpu_count": os.cpu_count(),
            "memory": memory_summary(),
            "gpus": gpus,
            "platform": platform.platform(),
        },
        "model_recommendation": whisper_model_recommendation(gpus),
        "gpu_runtime": get_worker_gpu_runtime_service().status(),
        "software_update": get_worker_software_update_service().status(),
        "readiness": worker_readiness_service.snapshot(),
        "effective_config": {
            "model": service.settings.default_model,
            "device": service.settings.device,
            "compute_type": service.settings.compute_type,
            "subtitle_workers": service.settings.max_workers,
            "translation_workers": service.settings.translation_max_workers,
            "safe_limits": safe_limits,
        },
        "jobs": {
            "total": len(jobs),
            "active": len(active_jobs),
            "items": jobs[:10],
        },
        "transcode_jobs": {
            "total": len(all_transcode_items),
            "active": len(active_transcode),
            "items": transcode_items,
        },
        "path_map": service.settings.path_map,
        "updated_at": time.time(),
    }
