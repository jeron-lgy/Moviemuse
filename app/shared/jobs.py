"""Job history limits and the common subtitle job response format."""

from __future__ import annotations

import os
from typing import Any

from .subtitle_service import SubtitleJob


SUBTITLE_FILE_KINDS = {"original_srt", "translated_srt", "bilingual_srt", "original_vtt", "translated_vtt"}
IN_MEMORY_JOB_HISTORY_LIMIT = max(20, int(os.getenv("IN_MEMORY_JOB_HISTORY_LIMIT", "200")))


def prune_finished_job_registry(registry: dict[str, dict[str, Any]], *, limit: int = IN_MEMORY_JOB_HISTORY_LIMIT) -> None:
    overflow = len(registry) - max(1, limit)
    if overflow <= 0:
        return
    terminal = [
        (job_id, job)
        for job_id, job in registry.items()
        if str(job.get("status") or "") in {"completed", "failed", "cancelled", "worker_done"}
    ]
    terminal.sort(key=lambda item: float(item[1].get("finished_at") or item[1].get("created_at") or 0))
    for job_id, _ in terminal[:overflow]:
        registry.pop(job_id, None)


def job_payload(job: SubtitleJob | dict[str, Any]) -> dict[str, object]:
    if isinstance(job, dict):
        payload: dict[str, object] = dict(job)
    else:
        payload = {
            "id": job.id,
            "status": job.status,
            "progress": job.progress,
            "message": job.message,
            "video_path": job.video_path,
            "output_dir": job.output_dir,
            "source_language": job.source_language,
            "target_language": job.target_language,
            "detected_language": job.detected_language,
            "model": job.model,
            "translate": job.translate,
            "translate_backend": job.translate_backend,
            "duration": job.duration,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "original_srt": job.original_srt,
            "translated_srt": job.translated_srt,
            "bilingual_srt": job.bilingual_srt,
            "original_vtt": job.original_vtt,
            "translated_vtt": job.translated_vtt,
            "error": job.error,
        }
    translation_failure = (
        str(payload.get("status") or "") == "failed"
        and bool(payload.get("translate"))
        and bool(payload.get("original_srt"))
        and not bool(payload.get("translated_srt"))
    )
    payload["failure_stage"] = "translation" if translation_failure else "transcription" if str(payload.get("status") or "") == "failed" else ""
    payload["partial_success"] = translation_failure
    return payload
