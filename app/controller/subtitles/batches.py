"""Build and submit subtitle batches from scans and saved selections."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import RedirectResponse

from . import remote
from ...shared.runtime import settings
from ...shared.subtitle_runtime import SubtitleRuntime
from ..path_mapping import rewrite_subtitle_payload
from ..subtitle_cache import load_pending_subtitle_batch, subtitle_batch_dir
from .submission import SubtitleSubmission


@dataclass
class SubtitleBatches:
    submission: SubtitleSubmission
    subtitle_runtime: SubtitleRuntime

    def create_subtitle_jobs_from_scan(self, paths: list[str] = Form(default=[])) -> RedirectResponse:
        if not paths:
            return RedirectResponse("/subtitles", status_code=303)
        result = self.submit_paths(paths)
        return RedirectResponse(f"/subtitles?submitted={result['submitted']}&failed={result['failed']}", status_code=303)

    def submit_paths(self, paths: list[str]) -> dict:
        unique_paths = list(dict.fromkeys(paths))
        template = self.submission.subtitle_job_payload_for_path(unique_paths[0])
        payloads = [dict(template, video_path=path) for path in unique_paths]
        if remote.backend_url():
            threading.Thread(target=self.submission.submit_subtitle_jobs_bulk_background, args=(payloads,), daemon=True).start()
            return dict(submitted=len(payloads), failed=0, background=True)
        job_ids = []
        try:
            result = self.submission.submit_subtitle_jobs_bulk(payloads)
            submitted = int(result.get("submitted") or 0)
            failed = max(0, len(payloads) - submitted)
            job_ids = [j["id"] for j in result.get("jobs") or [] if isinstance(j, dict) and j.get("id")]
        except Exception as exc:
            print(f"[MovieMuse] failed to submit subtitle jobs: {exc}", flush=True)
            submitted = 0
            failed = len(payloads)
        return dict(submitted=submitted, failed=failed, background=False, job_ids=job_ids)

    def create_subtitle_job_from_form(
        self,
        video_path: str = Form(...),
        output_dir: str = Form(default=""),
        source_language: str = Form(default=""),
        target_language: str = Form(default="zh"),
        model: str = Form(default=""),
        translate: str | None = Form(default=None),
        translate_backend: str = Form(default="auto"),
    ) -> RedirectResponse:
        payload = {
            "video_path": video_path,
            "output_dir": output_dir or None,
            "source_language": source_language or None,
            "target_language": target_language or "zh",
            "model": model or None,
            "translate": translate == "on" and translate_backend != "none",
            "translate_backend": translate_backend or "google",
        }
        if remote.backend_url():
            remote.remote_post_json("/api/subtitle/jobs", rewrite_subtitle_payload(payload))
        else:
            service = self.subtitle_runtime.get_subtitle_service()
            try:
                service.create_job(**payload)
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse("/subtitles", status_code=303)

    def submit_subtitle_batch(
        self,
        batch_id: str,
        paths: list[str] = Form(default=[]),
        output_dir: str = Form(default=""),
        source_language: str = Form(default=""),
        target_language: str = Form(default="zh"),
        model: str = Form(default=""),
        translate: str | None = Form(default=None),
        translate_backend: str = Form(default="auto"),
    ) -> RedirectResponse:
        _, _, data_dir = settings()
        batch_paths = paths
        if not batch_paths:
            pending = load_pending_subtitle_batch(data_dir, batch_id)
            batch_paths = [str(path) for path in pending.get("paths", [])] if pending else []
        submitted = 0
        failures = 0
        for path in batch_paths:
            try:
                self.submission.submit_subtitle_job(
                    video_path=path,
                    output_dir=output_dir or None,
                    source_language=source_language or None,
                    target_language=target_language or "zh",
                    model=model or None,
                    translate=translate == "on" and translate_backend != "none",
                    translate_backend=translate_backend or "google",
                )
                submitted += 1
            except Exception:
                failures += 1
                continue
        batch_path = subtitle_batch_dir(data_dir) / f"{batch_id}.json"
        if submitted and batch_path.exists():
            batch_path.unlink()
        if submitted:
            return RedirectResponse(f"/subtitles?submitted={submitted}&failed={failures}", status_code=303)
        return RedirectResponse(f"/subtitles?batch={batch_id}&failed={failures}", status_code=303)

    def api_get_subtitle_batch(self, batch_id: str) -> dict[str, object]:
        _, _, data_dir = settings()
        pending = load_pending_subtitle_batch(data_dir, batch_id)
        if not pending:
            raise HTTPException(status_code=404, detail="字幕批次不存在或已提交")
        return pending

    def api_submit_subtitle_batch(self, batch_id: str, payload: dict[str, Any]) -> dict[str, object]:
        _, _, data_dir = settings()
        pending = load_pending_subtitle_batch(data_dir, batch_id)
        if not pending:
            raise HTTPException(status_code=404, detail="字幕批次不存在或已提交")
        batch_paths = [str(path) for path in pending.get("paths", [])]
        submitted = 0
        failures: list[dict[str, str]] = []
        for path in batch_paths:
            try:
                self.submission.submit_subtitle_job(
                    video_path=path,
                    output_dir=str(payload.get("output_dir") or "") or None,
                    source_language=str(payload.get("source_language") or "") or None,
                    target_language=str(payload.get("target_language") or "zh") or "zh",
                    model=str(payload.get("model") or "") or None,
                    translate=bool(payload.get("translate", True)) and str(payload.get("translate_backend") or "google") != "none",
                    translate_backend=str(payload.get("translate_backend") or "google"),
                )
                submitted += 1
            except Exception as exc:
                failures.append({"path": path, "error": str(exc)})
        if submitted:
            batch_path = subtitle_batch_dir(data_dir) / f"{batch_id}.json"
            if batch_path.exists():
                batch_path.unlink()
        return {"status": "ok", "submitted": submitted, "failed": len(failures), "failures": failures}

    def register_scan(self, app: FastAPI) -> None:
        app.add_api_route("/scan/subtitles", self.create_subtitle_jobs_from_scan, methods=["POST"])

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/subtitles/jobs", self.create_subtitle_job_from_form, methods=["POST"])
        app.add_api_route("/subtitles/batches/{batch_id}/submit", self.submit_subtitle_batch, methods=["POST"])
        app.add_api_route("/api/subtitle/batches/{batch_id}", self.api_get_subtitle_batch, methods=["GET"])
        app.add_api_route("/api/subtitle/batches/{batch_id}/submit", self.api_submit_subtitle_batch, methods=["POST"])
