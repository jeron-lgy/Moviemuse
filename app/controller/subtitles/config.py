"""Keep console preferences separate from hardware settings owned by the compute node."""

from __future__ import annotations

from typing import Any

from . import remote
from ...shared.compute_settings import (
    REMOTE_COMPUTE_SETTING_KEYS,
    SAVED_COMPUTE_SETTING_KEYS,
    WORKER_LOCAL_SETTING_KEYS,
    compute_settings_payload,
    redact_secret_settings,
    restore_secret_placeholders,
    translation_backend_options,
)
from ...shared.runtime import settings
from ...shared.subtitle_service import load_compute_config, load_subtitle_settings, save_compute_config


def remote_compute_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    result = {key: payload[key] for key in REMOTE_COMPUTE_SETTING_KEYS if key in payload}
    if bool(payload.get("subtitle_workers_auto")):
        result["subtitle_max_workers"] = 999
    return result


def current_remote_compute_settings_payload() -> dict[str, Any]:
    """Build the authoritative Worker settings from the controller's saved config."""
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    saved_settings = load_subtitle_settings(data_dir)
    return remote_compute_settings_payload(compute_settings_payload(saved_settings, config))


def sync_remote_compute_settings() -> dict[str, Any]:
    if not remote.backend_url():
        return {"status": "skipped", "reason": "local_compute"}
    return remote.remote_post_json("/api/compute/settings", current_remote_compute_settings_payload())


def overlay_saved_console_settings(visible_settings: Any, console_config: dict[str, Any] | None = None) -> dict[str, object]:
    """Keep freshly saved console settings from being hidden by stale worker defaults."""
    base = dict(visible_settings) if isinstance(visible_settings, dict) else {}
    _, _, data_dir = settings()
    config = console_config if isinstance(console_config, dict) else load_compute_config(data_dir)
    console_settings = compute_settings_payload(load_subtitle_settings(data_dir), config)
    for key in SAVED_COMPUTE_SETTING_KEYS:
        if key in config and key in console_settings:
            base[key] = console_settings[key]
    return base or console_settings


def console_settings_payload() -> dict[str, object]:
    """Return saved console settings without requiring a live worker."""
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    saved_settings = load_subtitle_settings(data_dir)
    return redact_secret_settings({
        **compute_settings_payload(saved_settings, config),
        "default_model": saved_settings.default_model,
        "model_dir": str(saved_settings.model_dir) if saved_settings.model_dir else "",
        "device": saved_settings.device,
        "compute_type": saved_settings.compute_type,
        "max_workers": saved_settings.max_workers,
        "default_output_dir": str(saved_settings.default_output_dir) if saved_settings.default_output_dir else "",
        "translation_backends": translation_backend_options(saved_settings),
        "local_models": [],
    })


def save_console_compute_config(payload: dict[str, Any]) -> dict[str, Any]:
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    payload = restore_secret_placeholders(payload, config)
    for key in WORKER_LOCAL_SETTING_KEYS:
        config.pop(key, None)
        payload.pop(key, None)
    config.update(payload)
    save_compute_config(data_dir, config)
    return config
