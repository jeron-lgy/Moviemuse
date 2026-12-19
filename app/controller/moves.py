"""Duplicate preview, storage moves and the in-memory move queue."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from ..shared.jobs import prune_finished_job_registry
from ..shared.runtime import settings
from .storage import MoveRequest, MoveResult, Storage


move_jobs: dict[str, dict[str, Any]] = {}
move_jobs_lock = threading.Lock()


def move_result_payload(result: MoveResult) -> dict[str, object]:
    return {
        "source": str(result.source),
        "target": str(result.target),
        "status": result.status,
        "reason": result.reason,
        "mode": result.mode,
    }


def move_job_snapshot(job_id: str) -> dict[str, Any]:
    with move_jobs_lock:
        job = move_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="移动任务不存在")
        reconcile_move_job_locked(job)
        return json.loads(json.dumps(job, ensure_ascii=False))


def reconcile_move_job_locked(job: dict[str, Any]) -> None:
    if job.get("status") != "running" or job.get("processed"):
        return
    paths = [Path(path) for path in job.get("paths", []) if path]
    if not paths:
        return
    updated_at = float(job.get("updated_at") or job.get("created_at") or 0)
    if time.time() - updated_at < 3:
        return
    if all(not path.exists() for path in paths):
        total = int(job.get("total") or len(paths))
        job["processed"] = total
        job["moved"] = total
        job["skipped"] = 0
        job["failed"] = 0
        job["status"] = "completed"
        job["message"] = "文件已移动，进度已校准"
        job["current_path"] = ""
        job["updated_at"] = time.time()
        job["finished_at"] = time.time()


def create_move_job(paths: list[str]) -> str:
    unique_paths = list(dict.fromkeys(path for path in paths if path))
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id,
        "status": "queued",
        "total": len(unique_paths),
        "processed": 0,
        "moved": 0,
        "skipped": 0,
        "failed": 0,
        "paths": unique_paths,
        "current_path": "",
        "message": "等待开始移动",
        "items": [],
        "created_at": time.time(),
        "updated_at": time.time(),
        "finished_at": None,
    }
    with move_jobs_lock:
        move_jobs[job_id] = job
        prune_finished_job_registry(move_jobs)
    thread = threading.Thread(target=run_move_job, args=(job_id, unique_paths), daemon=True)
    thread.start()
    return job_id


def run_move_job(job_id: str, paths: list[str]) -> None:
    with move_jobs_lock:
        move_jobs[job_id]["status"] = "running"
        move_jobs[job_id]["updated_at"] = time.time()
        move_jobs[job_id]["message"] = "正在移动文件"
    try:
        media_dirs, trash_dir, data_dir = settings()
        store = Storage(data_dir, trash_dir, media_dirs)

        def on_progress(index: int, total: int, result: MoveResult) -> None:
            payload = move_result_payload(result)
            with move_jobs_lock:
                job = move_jobs[job_id]
                job["processed"] = index
                job["total"] = total
                job["current_path"] = str(result.source)
                job["message"] = result.reason
                job["updated_at"] = time.time()
                job["items"].append(payload)
                if result.status == "moved":
                    job["moved"] += 1
                elif result.status == "skipped":
                    job["skipped"] += 1
                elif result.status == "failed":
                    job["failed"] += 1

        store.move_to_trash([MoveRequest(source=Path(path)) for path in paths], on_progress=on_progress)
        with move_jobs_lock:
            job = move_jobs[job_id]
            job["status"] = "completed" if not job["failed"] else "failed"
            job["message"] = "移动完成" if not job["failed"] else "部分文件移动失败"
            job["updated_at"] = time.time()
            job["finished_at"] = time.time()
    except Exception as exc:
        with move_jobs_lock:
            job = move_jobs[job_id]
            job["status"] = "failed"
            job["message"] = str(exc)
            job["failed"] = job.get("failed", 0) or len(paths)
            job["updated_at"] = time.time()
            job["finished_at"] = time.time()


def register_move_routes(app: FastAPI) -> None:
    @app.post("/preview")
    def preview(paths: list[str] = Form(default=[])) -> dict[str, object]:
        media_dirs, trash_dir, data_dir = settings()
        store = Storage(data_dir, trash_dir, media_dirs)
        selected = store.preview(paths)
        return {
            "trash_dir": str(trash_dir),
            "selected": [
                {
                    "source": str(item.source),
                    "target": str(item.target),
                    "status": item.status,
                    "reason": item.reason,
                    "mode": item.mode,
                }
                for item in selected
            ],
        }

    @app.post("/move")
    def move(paths: list[str] = Form(default=[])) -> RedirectResponse:
        job_id = create_move_job(paths)
        return RedirectResponse(f"/move/jobs/{job_id}", status_code=303)

    @app.post("/move/jobs")
    def start_move_job(paths: list[str] = Form(default=[])) -> RedirectResponse:
        job_id = create_move_job(paths)
        return RedirectResponse(f"/move/jobs/{job_id}", status_code=303)

    @app.get("/move/jobs/{job_id}", response_class=HTMLResponse)
    def move_job_page(job_id: str) -> RedirectResponse:
        move_job_snapshot(job_id)
        return RedirectResponse(f"/duplicates?move_job={job_id}", status_code=307)

    @app.get("/api/move/jobs/{job_id}")
    def api_move_job(job_id: str) -> dict[str, object]:
        return move_job_snapshot(job_id)
