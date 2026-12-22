"""Subtitle job, upload and file endpoints for local execution and remote forwarding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import remote
from ...shared.access import require_subtitle_token, subtitle_upload_max_bytes
from ...shared.jobs import SUBTITLE_FILE_KINDS, job_payload
from ...shared.subtitle_runtime import SubtitleRuntime
from ...shared.runtime import worker_id
from ..path_mapping import rewrite_subtitle_payload
from ..subtitle_cache import remove_subtitle_job_cache, subtitle_job_from_result, upsert_subtitle_job_cache
from .submission import SubtitleSubmission


class SubtitleJobCreate(BaseModel):
    video_path: str = Field(..., description="本机路径、UNC 路径，或通过后端 SUBTITLE_PATH_MAP 映射的 Unraid 路径")
    output_dir: str | None = Field(default=None, description="字幕输出目录；为空则写到视频同目录")
    source_language: str | None = Field(default=None, description="原语言，例如 ja/en/zh；为空自动识别")
    target_language: str = Field(default="zh", description="目标语言，例如 zh/en")
    model: str | None = Field(default=None, description="Whisper 模型，例如 large-v3、medium")
    translate: bool = True
    translate_backend: str = "google"


def proxy_subtitle_file(job_id: str, kind: str) -> Response:
    try:
        with remote.remote_http_client(timeout=120) as client:
            response = client.get(
                f"{remote.backend_url()}/api/subtitle/jobs/{job_id}/files/{kind}",
                headers=remote.backend_headers(),
            )
            response.raise_for_status()
            headers = {}
            content_disposition = response.headers.get("content-disposition")
            if content_disposition:
                headers["content-disposition"] = content_disposition
            return Response(
                content=response.content,
                media_type=response.headers.get("content-type", "application/octet-stream"),
                headers=headers,
            )
    except httpx.HTTPStatusError as exc:
        remote.raise_remote_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc


@dataclass
class SubtitleJobs:
    subtitle_runtime: SubtitleRuntime
    submission: SubtitleSubmission

    def api_list_subtitle_jobs(self, limit: int = 0) -> dict[str, object]:
        if remote.backend_url():
            return self.submission.subtitle_jobs_payload_from_remote_or_cache(limit)
        service = self.subtitle_runtime.get_subtitle_service()
        jobs = [job_payload(job) for job in service.list_jobs(limit or None)]
        active = [job for job in jobs if job.get("status") in {"queued", "running", "translating"}]
        return {"jobs": jobs, "total": len(jobs), "active": len(active)}

    def api_create_subtitle_job(self, payload: SubtitleJobCreate) -> dict[str, object]:
        if remote.backend_url():
            result = remote.remote_post_json("/api/subtitle/jobs", rewrite_subtitle_payload(payload.model_dump()))
            upsert_subtitle_job_cache(subtitle_job_from_result(result))
            return result
        service = self.subtitle_runtime.get_subtitle_service()
        try:
            job = service.create_job(
                video_path=payload.video_path,
                output_dir=payload.output_dir,
                source_language=payload.source_language,
                target_language=payload.target_language,
                model=payload.model,
                translate=payload.translate,
                translate_backend=payload.translate_backend,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**job_payload(job), "worker_id": worker_id()}

    def api_create_subtitle_jobs_bulk(self, payload: dict[str, Any]) -> dict[str, object]:
        raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(raw_jobs, list):
            raise HTTPException(status_code=400, detail="jobs must be a list")
        if remote.backend_url():
            rewritten = [rewrite_subtitle_payload(dict(item)) for item in raw_jobs if isinstance(item, dict)]
            result = remote.remote_post_json("/api/subtitle/jobs/bulk", {"jobs": rewritten}, timeout=120)
            if isinstance(result, dict):
                for item in result.get("jobs", []) or []:
                    upsert_subtitle_job_cache(item)
            return result
        service = self.subtitle_runtime.get_subtitle_service()
        try:
            jobs = service.create_jobs([dict(item) for item in raw_jobs if isinstance(item, dict)])
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "submitted": len(jobs), "jobs": [job_payload(job) for job in jobs]}

    async def api_retry_failed_subtitle_jobs(self, request: Request) -> dict[str, object]:
        payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        if not isinstance(payload, dict):
            payload = {}
        translate_backend = str(payload.get("translate_backend") or self.submission.current_subtitle_job_defaults()["translate_backend"])
        retry_payload = {"translate_backend": translate_backend}
        if remote.backend_url():
            result = remote.remote_post_json("/api/subtitle/jobs/retry-failed", retry_payload)
            if isinstance(result, dict):
                for item in result.get("jobs", []) or []:
                    upsert_subtitle_job_cache(item)
            return result
        try:
            jobs = self.subtitle_runtime.get_subtitle_service().retry_failed_jobs(translate_backend=translate_backend)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "ok",
            "count": len(jobs),
            "jobs": [job_payload(job) for job in jobs],
        }

    async def api_retry_subtitle_job(self, job_id: str, request: Request) -> dict[str, object]:
        payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        if not isinstance(payload, dict):
            payload = {}
        translate_backend = str(payload.get("translate_backend") or self.submission.current_subtitle_job_defaults()["translate_backend"])
        retry_payload = {"translate_backend": translate_backend}
        repair_only = payload.get("subtitle_repair_only") is True
        if repair_only:
            retry_payload["subtitle_repair_only"] = True
        if remote.backend_url():
            result = remote.remote_post_json(f"/api/subtitle/jobs/{job_id}/retry", retry_payload)
            upsert_subtitle_job_cache(subtitle_job_from_result(result))
            return result
        if payload.get("worker_id") and payload["worker_id"] != worker_id():
            raise HTTPException(status_code=409, detail="字幕任务属于另一台接收端")
        try:
            job = self.subtitle_runtime.get_subtitle_service().retry_job(
                job_id, translate_backend=translate_backend, subtitle_repair_only=repair_only,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "job": job_payload(job)}

    def api_cancel_subtitle_job(self, job_id: str, payload: dict[str, Any] | None = None) -> dict[str, object]:
        if remote.backend_url():
            result = remote.remote_post_json(f"/api/subtitle/jobs/{job_id}/cancel", {})
            upsert_subtitle_job_cache(subtitle_job_from_result(result))
            return result
        if payload and payload.get("worker_id") and payload["worker_id"] != worker_id():
            raise HTTPException(status_code=409, detail="字幕任务属于另一台接收端")
        try:
            job = self.subtitle_runtime.get_subtitle_service().cancel_job(job_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "cancelled", "job": job_payload(job)}

    def api_delete_subtitle_job(self, job_id: str) -> dict[str, object]:
        if remote.backend_url():
            result = remote.remote_delete(f"/api/subtitle/jobs/{job_id}")
            remove_subtitle_job_cache(job_id)
            return result
        try:
            job = self.subtitle_runtime.get_subtitle_service().delete_job(job_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "deleted": job_payload(job)}

    async def api_upload_subtitle_job(
        self,
        file: UploadFile = File(...),
        source_language: str | None = Form(default=None),
        target_language: str = Form(default="zh"),
        model: str | None = Form(default=None),
        translate: bool = Form(default=True),
    ) -> dict[str, object]:
        max_bytes = subtitle_upload_max_bytes()
        if file.size is not None and file.size > max_bytes:
            raise HTTPException(status_code=413, detail=f"上传文件超过 {max_bytes // (1024 ** 3)} GiB 限制")
        await file.seek(0)
        if remote.backend_url():
            files = {"file": (file.filename or "upload.mkv", file.file, file.content_type or "application/octet-stream")}
            data = {
                "source_language": source_language or "",
                "target_language": target_language,
                "model": model or "",
                "translate": str(translate).lower(),
            }
            try:
                with remote.remote_http_client(timeout=None) as client:
                    response = client.post(
                        f"{remote.backend_url()}/api/subtitle/upload",
                        headers=remote.backend_headers(),
                        files=files,
                        data=data,
                    )
                    response.raise_for_status()
                    return response.json()
            except httpx.HTTPStatusError as exc:
                remote.raise_remote_error(exc)
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc

        service = self.subtitle_runtime.get_subtitle_service()
        try:
            saved_path = service.save_upload_stream(file.filename or "upload.mkv", file.file, max_bytes)
            job = service.create_job(
                video_path=str(saved_path),
                source_language=source_language,
                target_language=target_language,
                model=model,
                translate=translate,
                translate_backend="google",
            )
        except ValueError as exc:
            status_code = 413 if "超过" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        return job_payload(job)

    def api_get_subtitle_job(self, job_id: str, expected_worker_id: str = "") -> dict[str, object]:
        if remote.backend_url():
            return remote.remote_get(f"/api/subtitle/jobs/{job_id}")
        if expected_worker_id and expected_worker_id != worker_id():
            raise HTTPException(status_code=409, detail="字幕任务属于另一台接收端")
        service = self.subtitle_runtime.get_subtitle_service()
        job = service.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {**job_payload(job), "worker_id": worker_id()}

    def api_download_subtitle_file(self, job_id: str, kind: str):
        if kind not in SUBTITLE_FILE_KINDS:
            raise HTTPException(status_code=400, detail="不支持的文件类型")
        if remote.backend_url():
            return proxy_subtitle_file(job_id, kind)
        service = self.subtitle_runtime.get_subtitle_service()
        try:
            path = service.file_for(job_id, kind)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(path, filename=path.name)

    def download_subtitle_file(self, job_id: str, kind: str):
        if kind not in SUBTITLE_FILE_KINDS:
            raise HTTPException(status_code=400, detail="不支持的文件类型")
        if remote.backend_url():
            return proxy_subtitle_file(job_id, kind)
        service = self.subtitle_runtime.get_subtitle_service()
        try:
            path = service.file_for(job_id, kind)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(path, filename=path.name)

    def register_routes(self, app: FastAPI, require_worker_compute_enabled: Callable[..., Any]) -> None:
        app.add_api_route(
            "/api/subtitle/jobs", self.api_list_subtitle_jobs,
            methods=["GET"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/subtitle/jobs", self.api_create_subtitle_job,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/bulk", self.api_create_subtitle_jobs_bulk,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/retry-failed", self.api_retry_failed_subtitle_jobs,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/{job_id}/retry", self.api_retry_subtitle_job,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/{job_id}/cancel", self.api_cancel_subtitle_job,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/{job_id}", self.api_delete_subtitle_job,
            methods=["DELETE"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/subtitle/upload", self.api_upload_subtitle_job,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token), Depends(require_worker_compute_enabled)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/{job_id}", self.api_get_subtitle_job,
            methods=["GET"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/subtitle/jobs/{job_id}/files/{kind}", self.api_download_subtitle_file,
            methods=["GET"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route("/subtitles/jobs/{job_id}/files/{kind}", self.download_subtitle_file, methods=["GET"])
