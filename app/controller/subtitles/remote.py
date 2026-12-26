"""HTTP requests from the console to its configured compute node."""

from __future__ import annotations

import os
import re
from typing import Any

import httpx
from fastapi import HTTPException

from ...shared.compute_protocol import negotiate
from ...shared.compute_settings import console_public_url, invalid_public_url
from ...shared.runtime import compute_node_only, frontend_api_token, settings
from ...shared.subtitle_service import load_compute_config
from ..path_mapping import parse_proxy_path_map


def backend_url() -> str:
    if compute_node_only():
        return ""
    _, _, data_dir = settings()
    configured = str(load_compute_config(data_dir).get("subtitle_backend_url", "")).strip().rstrip("/")
    if configured:
        return configured
    return os.getenv("SUBTITLE_BACKEND_URL", "").strip().rstrip("/")


def subtitle_public_url() -> str:
    configured = os.getenv("SUBTITLE_BACKEND_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        return configured
    if backend_url():
        return backend_url()
    return os.getenv("SUBTITLE_LOCAL_PUBLIC_URL", "http://127.0.0.1:18181").strip().rstrip("/")


def require_remote_callback_url(task_id: str) -> str:
    public_url = console_public_url()
    # Only the local launcher opts into a specific loopback pair. Never accept
    # a loopback callback for a LAN worker, even if settings change at runtime.
    local_pair = os.getenv("MOVIEMUSE_DEV_LOOPBACK_PAIR", "")
    local = re.fullmatch(r"http://127\.0\.0\.1:\d+,http://127\.0\.0\.1:\d+", local_pair) and (
        local_pair == f"{public_url},{backend_url()}"
    )
    if invalid_public_url(public_url) and not local:
        raise RuntimeError(
            "远程算力端回调地址未正确配置。请在算力端设置里填写 Unraid 回调地址，"
            "例如 http://unraid-host.local:18188，不能使用 UNRAID-IP、localhost 或 127.0.0.1。"
        )
    return f"{public_url}/api/postprocess/tasks/{task_id}/worker-done"


def backend_headers() -> dict[str, str]:
    _, _, data_dir = settings()
    token = str(load_compute_config(data_dir).get("subtitle_backend_token", "")).strip()
    if not token:
        token = os.getenv("SUBTITLE_BACKEND_TOKEN", "").strip()
    return {"X-API-Key": token} if token else {}


def remote_http_client(timeout: float | None = 30) -> httpx.Client:
    return httpx.Client(timeout=timeout, trust_env=False)


def remote_settings() -> dict[str, Any]:
    return {
        "whisper_model": os.getenv("WHISPER_MODEL", "large-v3"),
        "whisper_model_dir": "",
        "whisper_device": "cuda",
        "whisper_compute_type": "float16",
        "subtitle_max_workers": 1,
        "subtitle_workers_auto": True,
        "translation_max_workers": 1,
        "subtitle_output_dir": os.getenv("SUBTITLE_OUTPUT_DIR", ""),
        "subtitle_path_map": "",
        "default_translate_backend": "google",
        "google_translate_url": "https://translate.google.com/translate_a/single",
        "deepl_api_url": "https://api-free.deepl.com/v2/translate",
        "deepl_api_key": "",
        "openai_base_url": "",
        "openai_api_key": "",
        "openai_model": "gpt-4.1-mini",
        "openai_batch_size": 12,
        "openai_max_concurrency": 2,
        "openai_translation_style": "adult_natural",
        "openai_style_intensity": "medium",
        "openai_context_lines": 2,
        "openai_glossary": "",
        "ollama_url": "",
        "ollama_model": "qwen2.5:7b",
        "subtitle_api_token": "",
        "default_model": os.getenv("WHISPER_MODEL", "large-v3"),
        "device": "remote",
        "compute_type": "Windows 5090 后端",
        "default_output_dir": os.getenv("SUBTITLE_OUTPUT_DIR", "") or "后端决定",
        "path_map": parse_proxy_path_map() or [("Unraid 容器", backend_url())],
        "api_token": frontend_api_token(),
    }


def raise_remote_error(exc: httpx.HTTPStatusError) -> None:
    try:
        detail = exc.response.json().get("detail", exc.response.text)
    except Exception:
        detail = exc.response.text
    raise HTTPException(status_code=exc.response.status_code, detail=detail) from exc


def remote_get(path: str) -> dict[str, Any]:
    try:
        with remote_http_client(timeout=30) as client:
            response = client.get(f"{backend_url()}{path}", headers=backend_headers())
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        raise_remote_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc


def remote_get_with_timeout(path: str, timeout: float = 3.0) -> dict[str, Any]:
    try:
        with remote_http_client(timeout=timeout) as client:
            response = client.get(f"{backend_url()}{path}", headers=backend_headers())
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        raise_remote_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc


def remote_get_safe(path: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return remote_get(path), None
    except HTTPException as exc:
        return None, str(exc.detail)


def remote_post_json(path: str, payload: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
    endpoint = backend_url()
    headers = backend_headers()
    if path.startswith("/api/subtitle/jobs") or (path == "/api/transcode/jobs" and "protocol_version" not in payload):
        status = remote_get_with_timeout("/api/subtitle/node/status", timeout=8)
        protocol = negotiate(status)
        if endpoint != backend_url():
            raise HTTPException(status_code=409, detail="接收端已切换，请重新提交")
        if payload.get("worker_id") and payload["worker_id"] != status.get("worker_id"):
            raise HTTPException(status_code=409, detail="原接收端身份发生变化，未提交任务")
        if protocol:
            headers.update({"X-MovieMuse-Protocol": str(protocol["protocol_version"]),
                            "X-MovieMuse-Worker": status["worker_id"]})
            if path == "/api/transcode/jobs":
                payload = {**payload, **protocol, "worker_id": status["worker_id"]}
    try:
        with remote_http_client(timeout=timeout) as client:
            response = client.post(f"{endpoint}{path}", headers=headers, json=payload)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        raise_remote_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc


def remote_delete(path: str, timeout: float = 30) -> dict[str, Any]:
    try:
        with remote_http_client(timeout=timeout) as client:
            response = client.delete(f"{backend_url()}{path}", headers=backend_headers())
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        raise_remote_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接字幕后端: {exc}") from exc
