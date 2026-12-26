"""Report compute availability, pairing state and cached jobs to the console."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException

from . import remote
from ...shared.access import require_subtitle_token
from ...shared.compute_protocol import VERSION, incompatibility
from ...shared.compute_settings import (
    SECRET_PLACEHOLDER,
    redact_secret_settings,
    translation_backend_options,
    whisper_model_options,
)
from ...shared.jobs import job_payload
from ...shared.runtime import compute_node_only, settings
from ...shared.subtitle_runtime import SubtitleRuntime
from ...shared.subtitle_service import load_compute_config
from ..path_mapping import backend_path_preview
from ..subtitle_cache import load_subtitle_jobs_cache
from .config import console_settings_payload, overlay_saved_console_settings
from .submission import SubtitleSubmission


def offline_backend_status(error: str) -> dict[str, object]:
    cached_jobs = load_subtitle_jobs_cache(limit=10)
    return {
        "status": "offline",
        "online": False,
        "mode": "remote",
        "backend_url": remote.backend_url(),
        "error": error,
        "settings": console_settings_payload(),
        "hardware": None,
        "jobs": {
            "total": cached_jobs.get("total", 0),
            "active": cached_jobs.get("active", 0),
            "items": cached_jobs.get("jobs", []),
            "cached": True,
            "cache_updated_at": cached_jobs.get("cache_updated_at"),
        },
        "path_map": [],
        "updated_at": time.time(),
    }


@dataclass
class SubtitleStatus:
    local_node_status: Callable[[], dict[str, object]]
    submission: SubtitleSubmission
    subtitle_runtime: SubtitleRuntime

    def subtitle_backend_status(self) -> dict[str, object]:
        if not remote.backend_url():
            status = self.local_node_status()
            status["mode"] = "local"
            status["backend_url"] = ""
            return status
        try:
            status = remote.remote_get_with_timeout("/api/subtitle/node/status", timeout=8.0)
            if isinstance(status.get("settings"), dict):
                status["settings"] = redact_secret_settings(status.get("settings"))
            error = incompatibility(status)
            status["protocol_error"] = error
            status["protocol_mode"] = "incompatible" if error else ("negotiated" if "protocol_version" in status else "legacy")
            if not error and status["protocol_mode"] == "negotiated":
                status["negotiated_version"] = VERSION
            if error:
                status.update(status="incompatible", reachable=True, error=error)
            status["online"] = not error
            status["mode"] = "remote"
            status["backend_url"] = remote.backend_url()
            return status
        except HTTPException as exc:
            if exc.status_code == 401:
                status = offline_backend_status("算力端已找到，但尚未完成安全配对")
                status.update({
                    "status": "pairing_required",
                    "reachable": True,
                    "pairing_required": True,
                    "auth_error": str(exc.detail),
                })
                return status
            return offline_backend_status(str(exc.detail))

    def subtitle_console_payload(self) -> dict[str, object]:
        _, _, data_dir = settings()
        console_config = load_compute_config(data_dir)
        status = self.subtitle_backend_status()
        jobs: list[Any] = []
        backend_error = None
        if remote.backend_url():
            payload = self.submission.subtitle_jobs_payload_from_remote_or_cache(limit=0)
            jobs = list(payload.get("jobs", []))
            backend_error = str(payload.get("backend_error") or status.get("error") or "") or None
        else:
            jobs = [job_payload(job) for job in self.subtitle_runtime.get_subtitle_service().list_jobs()]
        visible_settings = redact_secret_settings(overlay_saved_console_settings(status.get("settings"), console_config))
        return {
            "connection": {
                "subtitle_backend_url": remote.backend_url() or str(console_config.get("subtitle_backend_url", "")),
                "subtitle_backend_token": SECRET_PLACEHOLDER if str(console_config.get("subtitle_backend_token", "")) else "",
            },
            "backend_status": status,
            "backend_error": backend_error,
            "jobs": jobs,
            "compute_settings": visible_settings,
            "path_preview": backend_path_preview(remote_status=status if status.get("online") else None),
            "translation_backends": (visible_settings or {}).get("translation_backends")
            or translation_backend_options(None),
            "model_options": whisper_model_options(),
        }

    def health(self) -> dict[str, str]:
        return {"status": "ok", "subtitle_mode": "remote" if remote.backend_url() else "local"}

    def api_subtitle_node_status(self) -> dict[str, object]:
        if remote.backend_url() and not compute_node_only():
            return {
                "status": "controller",
                "online": False,
                "mode": "remote_controller",
                "backend_url": remote.backend_url(),
                "error": "当前实例配置为控制端，本地计算服务未启动",
                "updated_at": time.time(),
            }
        return self.local_node_status()

    def api_subtitle_backend_status(self, sample_path: str | None = None) -> dict[str, object]:
        status = self.subtitle_backend_status()
        status["path_preview"] = backend_path_preview(
            sample_path=sample_path,
            remote_status=status if status.get("online") else None,
        )
        return status

    def register_node(self, app: FastAPI) -> None:
        app.add_api_route("/health", self.health, methods=["GET"])
        app.add_api_route(
            "/api/subtitle/node/status", self.api_subtitle_node_status,
            methods=["GET"],
            dependencies=[Depends(require_subtitle_token)],
        )

    def register_backend(self, app: FastAPI) -> None:
        app.add_api_route("/api/subtitle/backend/status", self.api_subtitle_backend_status, methods=["GET"])
