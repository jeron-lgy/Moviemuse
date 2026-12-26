"""Worker model, GPU, software update and readiness service lifetimes."""

from __future__ import annotations

import os
from typing import Any

from fastapi import HTTPException

from ..shared.compute_settings import WORKER_LOCAL_SETTING_KEYS
from ..shared.metrics import worker_safe_concurrency_limits
from ..shared.runtime import BASE_DIR, settings
from ..shared.subtitle_service import load_subtitle_settings
from .worker_gpu_runtime_service import WorkerGpuRuntimeService
from .worker_readiness_service import WorkerReadinessService
from .worker_service import WorkerModelService, WorkerRuntimeControl
from .worker_update_service import WorkerSoftwareUpdateService


worker_model_service: WorkerModelService | None = None
worker_runtime_control = WorkerRuntimeControl(settings()[2])
worker_software_update_service: WorkerSoftwareUpdateService | None = None
worker_gpu_runtime_service: WorkerGpuRuntimeService | None = None
worker_readiness_service = WorkerReadinessService()


def get_worker_model_service() -> WorkerModelService:
    global worker_model_service
    _, _, data_dir = settings()
    model_dir = load_subtitle_settings(data_dir).model_dir or (data_dir / "whisper-models")
    if worker_model_service is None or worker_model_service.model_dir.resolve() != model_dir.resolve():
        worker_model_service = WorkerModelService(model_dir)
    return worker_model_service


def get_worker_software_update_service() -> WorkerSoftwareUpdateService:
    global worker_software_update_service
    _, _, data_dir = settings()
    current_version = worker_build_version()
    cache_path = data_dir / "worker-software-update.json"
    if (
        worker_software_update_service is None
        or worker_software_update_service.current_version != current_version
        or worker_software_update_service.cache_path.resolve() != cache_path.resolve()
    ):
        worker_software_update_service = WorkerSoftwareUpdateService(current_version, cache_path)
    return worker_software_update_service


def get_worker_gpu_runtime_service() -> WorkerGpuRuntimeService:
    global worker_gpu_runtime_service
    _, _, data_dir = settings()
    package_root = BASE_DIR.parent
    if (
        worker_gpu_runtime_service is None
        or worker_gpu_runtime_service.data_dir != data_dir.resolve()
        or worker_gpu_runtime_service.package_root != package_root.resolve()
    ):
        worker_gpu_runtime_service = WorkerGpuRuntimeService(data_dir, package_root)
    return worker_gpu_runtime_service


def worker_build_version() -> str:
    return build_field("version", os.getenv("MOVIEMUSE_BUILD_VERSION", "").strip() or "dev")


def build_field(field: str, default: str = "local") -> str:
    build_info = BASE_DIR.parent / "BUILD-INFO.txt"
    if build_info.exists():
        try:
            for line in build_info.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == field and value.strip():
                    return value.strip()
        except OSError:
            pass
    return default


def require_worker_compute_enabled() -> None:
    try:
        worker_runtime_control.require_enabled()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def apply_worker_limits(
    payload: dict[str, Any], current: dict[str, Any], gpus: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply controller requests without allowing them to replace Worker-local decisions."""
    normalized = {key: value for key, value in payload.items() if key not in WORKER_LOCAL_SETTING_KEYS}
    limits = worker_safe_concurrency_limits(gpus)
    device = "cuda" if gpus else "cpu"
    compute_type = "float16" if gpus else "int8"
    for key, limit_name in (
        ("subtitle_max_workers", "subtitle"),
        ("translation_max_workers", "translation"),
    ):
        raw = normalized.get(key, current.get(f"controller_requested_{key}", current.get(key, 1)))
        try:
            requested = max(1, int(raw))
        except (TypeError, ValueError):
            requested = 1
        normalized[f"controller_requested_{key}"] = requested
        normalized[key] = min(requested, limits[limit_name])
    normalized.update({
        "whisper_device": device,
        "whisper_compute_type": compute_type,
        "worker_safe_subtitle_max_workers": limits["subtitle"],
        "worker_safe_translation_max_workers": limits["translation"],
        "worker_safe_transcode_max_workers": limits["transcode"],
    })
    return normalized
