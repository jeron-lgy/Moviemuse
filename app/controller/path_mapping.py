"""Map console media paths into worker paths and translate results back."""

from __future__ import annotations

import os
from typing import Any

from ..shared.runtime import settings
from ..shared.subtitle_service import load_compute_config


def parse_proxy_path_map() -> list[tuple[str, str]]:
    _, _, data_dir = settings()
    config = load_compute_config(data_dir)
    raw_parts = [
        str(config.get("subtitle_path_map", "") or ""),
        os.getenv("SUBTITLE_PROXY_PATH_MAP", ""),
    ]
    raw = "\n".join(part.strip() for part in raw_parts if part.strip())
    pairs: list[tuple[str, str]] = []
    for item in raw.replace("\n", ";").split(";"):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            source, target = item.split("=", 1)
        else:
            source, target = "/media", item
        source = source.strip().replace("\\", "/").rstrip("/")
        target = target.strip().rstrip("\\/")
        if source and not source.startswith("/"):
            source = f"/{source}"
        if source and target:
            pairs.append((source, target))
    return pairs


def rewrite_proxy_path(value: str | None) -> str | None:
    if not value:
        return value
    normalized = value.replace("\\", "/")
    for source, target in parse_proxy_path_map():
        if normalized == source or normalized.startswith(source + "/"):
            suffix = normalized[len(source) :].lstrip("/")
            if "\\" in target:
                windows_suffix = suffix.replace("/", "\\")
                return f"{target}\\{windows_suffix}" if suffix else target
            return f"{target}/{suffix}" if suffix else target
    return value


def rewrite_backend_path_to_console(value: str | None) -> str | None:
    if not value:
        return value
    normalized = value.replace("\\", "/")
    for source, target in parse_proxy_path_map():
        source_base = source.rstrip("\\/")
        clean_source = source.replace("\\", "/").rstrip("/")
        clean_target = target.replace("\\", "/").rstrip("/")
        if not clean_target:
            continue
        if normalized == clean_target or normalized.startswith(clean_target + "/"):
            suffix = normalized[len(clean_target) :].lstrip("/")
            if "\\" in source:
                windows_suffix = suffix.replace("/", "\\")
                return f"{source_base}\\{windows_suffix}" if suffix else source_base
            return f"{clean_source}/{suffix}" if suffix else clean_source
    return value


def rewrite_subtitle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    rewritten = dict(payload)
    rewritten["video_path"] = rewrite_proxy_path(rewritten.get("video_path"))
    rewritten["output_dir"] = rewrite_proxy_path(rewritten.get("output_dir"))
    return rewritten


def apply_path_pairs(value: str | None, pairs: list[tuple[str, str]]) -> str | None:
    if not value:
        return value
    normalized = value.replace("\\", "/")
    for source, target in pairs:
        clean_source = source.replace("\\", "/").rstrip("/")
        clean_target = target.rstrip("\\/").replace("\\", "/")
        if normalized == clean_source or normalized.startswith(clean_source + "/"):
            suffix = normalized[len(clean_source) :].lstrip("/")
            return f"{clean_target}/{suffix}" if suffix else clean_target
    return value


def remote_status_path_map(remote_status: dict[str, Any] | None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if not remote_status:
        return pairs
    for pair in remote_status.get("path_map", []) or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            pairs.append((str(pair[0]), str(pair[1])))
    return pairs


def backend_path_preview(sample_path: str | None = None, remote_status: dict[str, Any] | None = None) -> dict[str, object]:
    media_dirs, _, _ = settings()
    raw_path = sample_path or (str(media_dirs[0] / "电影/example.mkv") if media_dirs else "/media/电影/example.mkv")
    console_pairs = parse_proxy_path_map()
    console_output = apply_path_pairs(raw_path, console_pairs) or raw_path
    backend_pairs = remote_status_path_map(remote_status)
    backend_output = apply_path_pairs(console_output, backend_pairs) or console_output
    return {
        "input": raw_path,
        "console_output": console_output,
        "backend_output": backend_output,
        "console_pairs": console_pairs,
        "backend_pairs": backend_pairs,
    }
