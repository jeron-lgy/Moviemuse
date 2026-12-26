"""Translation options, credentials masking and compute settings on both sides."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .runtime import compute_node_only, settings
from .subtitle_runtime import SubtitleRuntime
from .subtitle_service import (
    load_compute_config,
    load_subtitle_settings,
    save_compute_config,
    translation_backend_config_error,
)


def invalid_public_url(value: str) -> bool:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return True
    if any(token in normalized for token in ("unraid-ip", "windows-ip", "your-unraid-ip", "your-windows-ip")):
        return True
    host = urlparse(normalized).hostname or ""
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def console_public_url() -> str:
    _, _, data_dir = settings()
    configured = str(load_compute_config(data_dir).get("console_public_url", "")).strip().rstrip("/")
    if configured:
        return configured
    for name in ("CONSOLE_PUBLIC_URL", "MOVIEMUSE_PUBLIC_URL", "SUBTITLE_CONSOLE_PUBLIC_URL"):
        configured = os.getenv(name, "").strip().rstrip("/")
        if configured:
            return configured
    return os.getenv("SUBTITLE_LOCAL_PUBLIC_URL", "http://127.0.0.1:18180").strip().rstrip("/")


def translation_backend_options(settings_obj: Any | None = None) -> list[dict[str, object]]:
    openai_base = getattr(settings_obj, "openai_base_url", "") if settings_obj else os.getenv("TRANSLATE_OPENAI_BASE_URL", "")
    openai_key = getattr(settings_obj, "openai_api_key", "") if settings_obj else os.getenv("TRANSLATE_OPENAI_API_KEY", "")
    deepl_key = getattr(settings_obj, "deepl_api_key", "") if settings_obj else os.getenv("DEEPL_API_KEY", "")
    ollama_url = getattr(settings_obj, "ollama_url", "") if settings_obj else os.getenv("OLLAMA_URL", "")
    ollama_model = getattr(settings_obj, "ollama_model", "") if settings_obj else os.getenv("OLLAMA_TRANSLATE_MODEL", "")
    return [
        {"id": "google", "name": "Google 免费翻译", "available": True, "note": "默认优先，无需 API Key，使用 translate.googleapis.com"},
        {"id": "deepl", "name": "DeepL API", "available": bool(deepl_key), "note": "填写 DeepL API Key 后可用，默认使用 api-free.deepl.com"},
        {"id": "deepseek", "name": "DeepSeek API", "available": bool(openai_base and openai_key), "note": "填写 Base URL、API Key 和模型名"},
        {"id": "ollama", "name": "本地 Ollama API", "available": bool(ollama_url and ollama_model), "note": "OLLAMA_URL / OLLAMA_TRANSLATE_MODEL"},
    ]


def effective_translation_settings(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge a partial settings request with saved values before validating it."""
    _, _, data_dir = settings()
    current = dict(existing) if isinstance(existing, dict) else load_compute_config(data_dir)
    merged = {**current, **payload}
    return compute_settings_payload(load_subtitle_settings(data_dir), merged)


def ensure_translation_settings_valid(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    effective = effective_translation_settings(payload, existing)
    backend = str(effective.get("default_translate_backend") or "google")
    error = translation_backend_config_error(backend, effective)
    if error:
        raise ValueError(f"{error} 请先补全配置并通过翻译测试后再保存。")
    return effective


SECRET_PLACEHOLDER = "********"
SECRET_SETTING_KEYS = {
    "api_token",
    "deepl_api_key",
    "openai_api_key",
    "subtitle_api_token",
    "subtitle_backend_token",
}


def is_secret_placeholder(value: Any) -> bool:
    return str(value or "").strip() == SECRET_PLACEHOLDER


def redact_secret_settings(payload: dict[str, Any] | None) -> dict[str, Any]:
    redacted = dict(payload or {})
    for key in SECRET_SETTING_KEYS:
        if key in redacted and str(redacted.get(key) or ""):
            redacted[key] = SECRET_PLACEHOLDER
    return redacted


def redact_secret_response(payload: Any) -> Any:
    if isinstance(payload, dict):
        redacted = {key: redact_secret_response(value) for key, value in payload.items()}
        return redact_secret_settings(redacted)
    if isinstance(payload, list):
        return [redact_secret_response(item) for item in payload]
    return payload


def restore_secret_placeholders(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    existing = existing or {}
    restored = dict(payload or {})
    for key in SECRET_SETTING_KEYS:
        if key in restored and is_secret_placeholder(restored.get(key)):
            existing_value = existing.get(key)
            if existing_value not in (None, ""):
                restored[key] = existing_value
            else:
                restored.pop(key, None)
    return restored


def whisper_model_options() -> list[dict[str, str]]:
    return [
        {
            "id": "large-v3",
            "name": "large-v3",
            "note": "推荐 5090 使用，精度最高，适合电影字幕。",
            "url": "https://huggingface.co/Systran/faster-whisper-large-v3",
        },
        {
            "id": "large-v3-turbo",
            "name": "large-v3-turbo",
            "note": "速度更快，适合批量补字幕时优先尝试。",
            "url": "https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo",
        },
        {
            "id": "medium",
            "name": "medium",
            "note": "占用更低，适合临时降负载或 CPU 回退。",
            "url": "https://huggingface.co/Systran/faster-whisper-medium",
        },
    ]


def local_model_dirs(model_dir: Path | None) -> list[dict[str, object]]:
    if not model_dir or not model_dir.exists():
        return []
    entries: list[dict[str, object]] = []
    for child in sorted(model_dir.iterdir(), key=lambda item: item.name.lower()):
        if child.is_dir():
            size = sum(file.stat().st_size for file in child.rglob("*") if file.is_file())
            entries.append({"name": child.name, "path": str(child), "size": size})
    return entries


def bytes_label(value: int) -> str:
    size = float(value)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def compute_settings_payload(settings_obj: Any, config: dict[str, Any] | None = None) -> dict[str, object]:
    config = config or {}
    def value(key: str, attr: str, default: object) -> object:
        if key in config:
            return config[key]
        return getattr(settings_obj, attr, default)

    return {
        "whisper_model": value("whisper_model", "default_model", "large-v3"),
        "whisper_model_dir": str(value("whisper_model_dir", "model_dir", "") or ""),
        "whisper_device": value("whisper_device", "device", "cuda"),
        "whisper_compute_type": value("whisper_compute_type", "compute_type", "float16"),
        "subtitle_max_workers": value("subtitle_max_workers", "max_workers", 1),
        "subtitle_workers_auto": bool(config.get("subtitle_workers_auto", True)),
        "translation_max_workers": value("translation_max_workers", "translation_max_workers", 1),
        "subtitle_output_dir": str(value("subtitle_output_dir", "default_output_dir", "") or ""),
        "subtitle_path_map": config.get("subtitle_path_map", ""),
        "console_public_url": str(config.get("console_public_url", "") or console_public_url()),
        "default_translate_backend": value("default_translate_backend", "default_translate_backend", "google"),
        "google_translate_url": value("google_translate_url", "google_translate_url", "https://translate.google.com/translate_a/single"),
        "deepl_api_url": value("deepl_api_url", "deepl_api_url", "https://api-free.deepl.com/v2/translate"),
        "deepl_api_key": value("deepl_api_key", "deepl_api_key", ""),
        "openai_base_url": value("openai_base_url", "openai_base_url", ""),
        "openai_api_key": value("openai_api_key", "openai_api_key", ""),
        "openai_model": value("openai_model", "openai_model", "gpt-4.1-mini"),
        "openai_batch_size": value("openai_batch_size", "openai_batch_size", 12),
        "openai_max_concurrency": value("openai_max_concurrency", "openai_max_concurrency", 2),
        "openai_translation_style": value("openai_translation_style", "openai_translation_style", "adult_natural"),
        "openai_style_intensity": value("openai_style_intensity", "openai_style_intensity", "medium"),
        "openai_context_lines": value("openai_context_lines", "openai_context_lines", 2),
        "openai_glossary": value("openai_glossary", "openai_glossary", ""),
        "ollama_url": value("ollama_url", "ollama_url", ""),
        "ollama_model": value("ollama_model", "ollama_model", "qwen2.5:7b"),
        "subtitle_api_token": value("subtitle_api_token", "api_token", ""),
    }


SAVED_COMPUTE_SETTING_KEYS = {
    "whisper_model",
    "whisper_model_dir",
    "whisper_device",
    "whisper_compute_type",
    "subtitle_max_workers",
    "subtitle_workers_auto",
    "translation_max_workers",
    "subtitle_output_dir",
    "subtitle_path_map",
    "console_public_url",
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
    "subtitle_api_token",
}


REMOTE_COMPUTE_SETTING_KEYS = {
    "whisper_model",
    "subtitle_max_workers",
    "translation_max_workers",
    "subtitle_path_map",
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
}

WORKER_LOCAL_SETTING_KEYS = {
    "whisper_model_dir",
    "whisper_device",
    "whisper_compute_type",
}


@dataclass
class ComputeConfig:
    normalize_worker_compute_payload: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    subtitle_runtime: SubtitleRuntime

    def migrate_compute_config_ownership(self) -> None:
        _, _, data_dir = settings()
        current = load_compute_config(data_dir)
        if compute_node_only():
            migrated = {**current, **self.normalize_worker_compute_payload(current, current)}
        else:
            migrated = {key: value for key, value in current.items() if key not in WORKER_LOCAL_SETTING_KEYS}
        if migrated != current:
            save_compute_config(data_dir, migrated)

    def save_local_compute_settings(self, payload: dict[str, Any]) -> dict[str, object]:
        _, _, data_dir = settings()
        config = load_compute_config(data_dir)
        payload = restore_secret_placeholders(payload, config)
        ensure_translation_settings_valid(payload, config)
        if compute_node_only():
            payload = self.normalize_worker_compute_payload(payload, config)
        config.update(payload)
        save_compute_config(data_dir, config)
        restarted = self.subtitle_runtime.reset_subtitle_service_if_idle()
        if not restarted:
            self.subtitle_runtime.refresh_active_translation_settings(data_dir)
            print("[MovieMuse] settings saved; restart required after active jobs finish", flush=True)
        else:
            print("[MovieMuse] settings saved and reloaded", flush=True)
        return {"status": "ok", "restart_required": not restarted}
