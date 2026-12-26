"""Prepare subtitle requests and dispatch them locally or to a remote worker."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from . import remote
from ...shared.compute_settings import compute_settings_payload
from ...shared.jobs import job_payload
from ...shared.runtime import settings
from ...shared.subtitle_runtime import SubtitleRuntime
from ...shared.subtitle_service import load_compute_config
from ..path_mapping import rewrite_subtitle_payload
from ..subtitle_cache import (
    load_subtitle_jobs_cache,
    normalize_subtitle_job_items,
    save_subtitle_jobs_cache,
    subtitle_job_from_result,
    upsert_subtitle_job_cache,
)


@dataclass
class SubtitleSubmission:
    subtitle_runtime: SubtitleRuntime

    def subtitle_jobs_payload_from_remote_or_cache(self, limit: int = 0) -> dict[str, Any]:
        suffix = f"?limit={limit}" if limit else "?limit=0"
        try:
            payload = remote.remote_get(f"/api/subtitle/jobs{suffix}")
            jobs = normalize_subtitle_job_items(payload.get("jobs") if isinstance(payload, dict) else [])
            save_subtitle_jobs_cache(jobs)
            active = [job for job in jobs if job.get("status") in {"queued", "running", "translating"}]
            return {
                **(payload if isinstance(payload, dict) else {}),
                "jobs": jobs[:limit] if limit and limit > 0 else jobs,
                "total": len(jobs),
                "active": len(active),
                "cached": False,
            }
        except HTTPException as exc:
            cached = load_subtitle_jobs_cache(limit or None)
            cached["backend_error"] = str(exc.detail)
            return cached

    def submit_subtitle_job_for_path(self, path: str) -> dict[str, object]:
        defaults = self.current_subtitle_job_defaults()
        return self.submit_subtitle_job(
            video_path=path,
            output_dir=defaults["output_dir"],
            source_language=defaults["source_language"],
            target_language=defaults["target_language"],
            model=defaults["model"],
            translate=defaults["translate"],
            translate_backend=defaults["translate_backend"],
        )

    def subtitle_job_payload_for_path(self, path: str) -> dict[str, object]:
        defaults = self.current_subtitle_job_defaults()
        return {
            "video_path": path,
            "output_dir": defaults["output_dir"],
            "source_language": defaults["source_language"],
            "target_language": defaults["target_language"],
            "model": defaults["model"],
            "translate": defaults["translate"],
            "translate_backend": defaults["translate_backend"],
        }

    def current_subtitle_job_defaults(self) -> dict[str, Any]:
        _, _, data_dir = settings()
        config = load_compute_config(data_dir)
        settings_payload: dict[str, Any] = config
        if remote.backend_url():
            remote_status, _ = remote.remote_get_safe("/api/subtitle/node/status")
            if remote_status and isinstance(remote_status.get("settings"), dict):
                settings_payload = {**remote_status["settings"], **config}
        elif self.subtitle_runtime.subtitle_service is not None:
            settings_payload = compute_settings_payload(self.subtitle_runtime.subtitle_service.settings, config)
        translate_backend = str(settings_payload.get("default_translate_backend") or "google")
        return {
            "output_dir": settings_payload.get("subtitle_output_dir") or None,
            "source_language": None,
            "target_language": "zh",
            "model": settings_payload.get("whisper_model") or settings_payload.get("default_model") or None,
            "translate": translate_backend != "none",
            "translate_backend": translate_backend,
        }

    def submit_subtitle_job(
        self,
        video_path: str,
        output_dir: str | None = None,
        source_language: str | None = None,
        target_language: str = "zh",
        model: str | None = None,
        translate: bool = True,
        translate_backend: str = "google",
    ) -> dict[str, object]:
        payload = {
            "video_path": video_path,
            "output_dir": output_dir or None,
            "source_language": source_language or None,
            "target_language": target_language or "zh",
            "model": model or None,
            "translate": translate,
            "translate_backend": translate_backend or "google",
        }
        if remote.backend_url():
            result = remote.remote_post_json("/api/subtitle/jobs", rewrite_subtitle_payload(payload))
            upsert_subtitle_job_cache(subtitle_job_from_result(result))
            return result
        service = self.subtitle_runtime.get_subtitle_service()
        job = service.create_job(**payload)
        return job_payload(job)

    def submit_subtitle_jobs_bulk(self, payloads: list[dict[str, object]]) -> dict[str, object]:
        if not payloads:
            return {"status": "ok", "submitted": 0, "jobs": []}
        if remote.backend_url():
            rewritten = [rewrite_subtitle_payload(dict(payload)) for payload in payloads]
            result = remote.remote_post_json("/api/subtitle/jobs/bulk", {"jobs": rewritten}, timeout=120)
            if isinstance(result, dict):
                for item in result.get("jobs", []) or []:
                    upsert_subtitle_job_cache(item)
            return result
        service = self.subtitle_runtime.get_subtitle_service()
        jobs = service.create_jobs([dict(payload) for payload in payloads])
        return {"status": "ok", "submitted": len(jobs), "jobs": [job_payload(job) for job in jobs]}

    def submit_subtitle_jobs_bulk_background(self, payloads: list[dict[str, object]]) -> None:
        try:
            result = self.submit_subtitle_jobs_bulk(payloads)
            print(
                f"[MovieMuse] bulk subtitle submission accepted submitted={result.get('submitted', 0)}",
                flush=True,
            )
        except Exception as exc:
            print(f"[MovieMuse] bulk subtitle submission failed: {exc}", flush=True)
