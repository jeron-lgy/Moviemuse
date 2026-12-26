"""Lazily create the subtitle engine and refresh translators without interrupting active jobs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .runtime import settings
from .subtitle_service import SubtitleService, load_subtitle_settings


LIVE_TRANSLATION_SETTING_FIELDS = (
    "default_translate_backend",
    "google_translate_url",
    "deepl_api_url",
    "deepl_api_key",
    "openai_base_url",
    "openai_api_key",
    "openai_model",
    "openai_batch_size",
    "openai_max_concurrency",
    "openai_translation_style",
    "openai_style_intensity",
    "openai_context_lines",
    "openai_glossary",
    "ollama_url",
    "ollama_model",
)


@dataclass
class SubtitleRuntime:
    subtitle_service: SubtitleService | None = None

    def get_subtitle_service(self) -> SubtitleService:
        if self.subtitle_service is None:
            _, _, data_dir = settings()
            self.subtitle_service = SubtitleService(load_subtitle_settings(data_dir))
        return self.subtitle_service

    def reset_subtitle_service_if_idle(self) -> bool:
        if self.subtitle_service is None:
            return True
        active = [
            job
            for job in self.subtitle_service.list_jobs()
            if job.status in {"queued", "running", "translating"}
        ]
        if active:
            return False
        return self.close(timeout=5)

    def close(self, timeout: float) -> bool:
        """Retain a busy service when shutdown times out so it can be closed later."""
        if self.subtitle_service is not None:
            if not self.subtitle_service.close(timeout=timeout):
                return False
            self.subtitle_service = None
        return True

    def refresh_active_translation_settings(self, data_dir: Path) -> bool:
        """Apply saved translator credentials to active Whisper jobs without restarting their model runtime."""
        service = self.subtitle_service
        if service is None:
            return False
        refreshed = load_subtitle_settings(data_dir)
        with service.lock:
            for field_name in LIVE_TRANSLATION_SETTING_FIELDS:
                setattr(service.settings, field_name, getattr(refreshed, field_name))
        return True
