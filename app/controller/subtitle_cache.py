"""Remote subtitle job cache and pending batches on the controller."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from ..shared.runtime import settings


SUBTITLE_REMOTE_JOBS_CACHE_FILE = "subtitle_remote_jobs_cache.json"


def subtitle_jobs_cache_path(data_dir: Path) -> Path:
    return data_dir / SUBTITLE_REMOTE_JOBS_CACHE_FILE


def normalize_subtitle_job_items(jobs: Any) -> list[dict[str, Any]]:
    if not isinstance(jobs, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in jobs:
        if not isinstance(item, dict):
            continue
        job_id = str(item.get("id") or "").strip()
        if not job_id:
            continue
        normalized.append(dict(item))
    return normalized


def save_subtitle_jobs_cache(jobs: Any) -> dict[str, Any]:
    _, _, data_dir = settings()
    normalized = normalize_subtitle_job_items(jobs)
    data_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "jobs": normalized,
        "total": len(normalized),
        "updated_at": time.time(),
    }
    target = subtitle_jobs_cache_path(data_dir)
    tmp = target.with_suffix(f"{target.suffix}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return payload


def load_subtitle_jobs_cache(limit: int | None = None) -> dict[str, Any]:
    _, _, data_dir = settings()
    target = subtitle_jobs_cache_path(data_dir)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        payload = {}
    jobs = normalize_subtitle_job_items(payload.get("jobs") if isinstance(payload, dict) else [])
    active = [job for job in jobs if job.get("status") in {"queued", "running", "translating"}]
    visible_jobs = jobs[:limit] if limit and limit > 0 else jobs
    return {
        "jobs": visible_jobs,
        "total": len(jobs),
        "active": len(active),
        "cached": True,
        "cache_updated_at": payload.get("updated_at") if isinstance(payload, dict) else None,
    }


def upsert_subtitle_job_cache(job: Any) -> None:
    if not isinstance(job, dict) or not str(job.get("id") or "").strip():
        return
    cached = load_subtitle_jobs_cache(limit=0)
    jobs = [dict(item) for item in cached.get("jobs", []) if isinstance(item, dict)]
    job_id = str(job.get("id"))
    updated = False
    for index, item in enumerate(jobs):
        if str(item.get("id") or "") == job_id:
            jobs[index] = dict(job)
            updated = True
            break
    if not updated:
        jobs.insert(0, dict(job))
    save_subtitle_jobs_cache(jobs)


def subtitle_job_from_result(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    nested = result.get("job")
    if isinstance(nested, dict):
        return nested
    if str(result.get("id") or "").strip():
        return result
    return None


def remove_subtitle_job_cache(job_id: str) -> None:
    cached = load_subtitle_jobs_cache(limit=0)
    jobs = [
        dict(item)
        for item in cached.get("jobs", [])
        if isinstance(item, dict) and str(item.get("id") or "") != str(job_id)
    ]
    save_subtitle_jobs_cache(jobs)


def subtitle_batch_dir(data_dir: Path) -> Path:
    path = data_dir / "pending_subtitle_batches"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_pending_subtitle_batch(data_dir: Path, paths: list[str]) -> str:
    batch_id = uuid.uuid4().hex
    unique_paths = list(dict.fromkeys(path for path in paths if path))
    payload = {
        "id": batch_id,
        "created_at": time.time(),
        "paths": unique_paths,
    }
    (subtitle_batch_dir(data_dir) / f"{batch_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return batch_id


def load_pending_subtitle_batch(data_dir: Path, batch_id: str | None) -> dict[str, object] | None:
    if not batch_id:
        return None
    path = subtitle_batch_dir(data_dir) / f"{batch_id}.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload.get("paths"), list):
        return None
    return payload
