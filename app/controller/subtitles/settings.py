"""Terminal forms and JSON settings endpoints for subtitle and compute connections."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import remote
from ...shared.compute_settings import (
    ComputeConfig,
    SECRET_PLACEHOLDER,
    compute_settings_payload,
    ensure_translation_settings_valid,
    is_secret_placeholder,
    redact_secret_response,
    redact_secret_settings,
    restore_secret_placeholders,
)
from ...shared.runtime import compute_node_only, settings
from ...shared.subtitle_runtime import SubtitleRuntime
from ...shared.subtitle_service import load_compute_config
from ..ui import FRONTEND_DIST, frontend_app_response
from .config import (
    console_settings_payload,
    overlay_saved_console_settings,
    remote_compute_settings_payload,
    save_console_compute_config,
    sync_remote_compute_settings,
)
from .status import SubtitleStatus, offline_backend_status


@dataclass
class SubtitleSettingsAPI:
    compute_config: ComputeConfig
    subtitle_status: SubtitleStatus
    subtitle_runtime: SubtitleRuntime

    def terminal_console(self, saved: str = "", restart: str = "") -> RedirectResponse:
        if compute_node_only():
            return RedirectResponse("/worker", status_code=307)
        return RedirectResponse("/subtitles", status_code=307)

    def save_terminal_settings(
        self,
        whisper_model: str = Form(default="large-v3"),
        whisper_model_dir: str = Form(default=""),
        whisper_device: str = Form(default="cuda"),
        whisper_compute_type: str = Form(default="float16"),
        subtitle_max_workers: int = Form(default=1),
        translation_max_workers: int = Form(default=1),
        subtitle_output_dir: str = Form(default=""),
        subtitle_path_map: str = Form(default=""),
        default_translate_backend: str = Form(default="google"),
        google_translate_url: str = Form(default="https://translate.google.com/translate_a/single"),
        deepl_api_url: str = Form(default="https://api-free.deepl.com/v2/translate"),
        deepl_api_key: str = Form(default=""),
        openai_base_url: str = Form(default=""),
        openai_api_key: str = Form(default=""),
        openai_model: str = Form(default=""),
        openai_batch_size: int = Form(default=12),
        openai_max_concurrency: int = Form(default=2),
        openai_translation_style: str = Form(default="adult_natural"),
        openai_style_intensity: str = Form(default="medium"),
        openai_context_lines: int = Form(default=2),
        openai_glossary: str = Form(default=""),
        ollama_url: str = Form(default=""),
        ollama_model: str = Form(default=""),
        subtitle_api_token: str = Form(default=""),
    ) -> RedirectResponse:
        result = self.compute_config.save_local_compute_settings(
            {
                "whisper_model": whisper_model,
                "whisper_model_dir": whisper_model_dir,
                "whisper_device": whisper_device,
                "whisper_compute_type": whisper_compute_type,
                "subtitle_max_workers": subtitle_max_workers,
                "translation_max_workers": translation_max_workers,
                "subtitle_output_dir": subtitle_output_dir,
                "subtitle_path_map": subtitle_path_map,
                "default_translate_backend": default_translate_backend,
                "google_translate_url": google_translate_url,
                "deepl_api_url": deepl_api_url,
                "deepl_api_key": deepl_api_key,
                "openai_base_url": openai_base_url,
                "openai_api_key": openai_api_key,
                "openai_model": openai_model,
                "openai_batch_size": openai_batch_size,
                "openai_max_concurrency": openai_max_concurrency,
                "openai_translation_style": openai_translation_style,
                "openai_style_intensity": openai_style_intensity,
                "openai_context_lines": openai_context_lines,
                "openai_glossary": openai_glossary,
                "ollama_url": ollama_url,
                "ollama_model": ollama_model,
                "subtitle_api_token": subtitle_api_token,
            }
        )
        restarted = not result.get("restart_required")
        suffix = "saved=1" if restarted else "saved=1&restart=1"
        return RedirectResponse(f"/subtitles?{suffix}", status_code=303)

    def subtitles(
        self,
        request: Request,
        batch: str | None = None,
        submitted: int = 0,
        failed: int = 0,
    ) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to manage subtitle jobs.", media_type="text/plain")
        return frontend_app_response()

    def subtitle_compare_page(self) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to compare subtitle translations.", media_type="text/plain")
        return frontend_app_response()

    def subtitle_frontend_asset(self, asset_path: str) -> FileResponse:
        path = (FRONTEND_DIST / asset_path).resolve()
        try:
            path.relative_to(FRONTEND_DIST.resolve())
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="资源不存在") from exc
        if not path.exists() or not path.is_file():
            raise HTTPException(status_code=404, detail="资源不存在")
        return FileResponse(path)

    def save_subtitle_backend_settings(
        self,
        whisper_model: str = Form(default="large-v3"),
        whisper_model_dir: str = Form(default=""),
        whisper_device: str = Form(default="cuda"),
        whisper_compute_type: str = Form(default="float16"),
        subtitle_max_workers: int = Form(default=1),
        translation_max_workers: int = Form(default=1),
        subtitle_output_dir: str = Form(default=""),
        subtitle_path_map: str = Form(default=""),
        default_translate_backend: str = Form(default="google"),
        google_translate_url: str = Form(default="https://translate.google.com/translate_a/single"),
        deepl_api_url: str = Form(default="https://api-free.deepl.com/v2/translate"),
        deepl_api_key: str = Form(default=""),
        openai_base_url: str = Form(default=""),
        openai_api_key: str = Form(default=""),
        openai_model: str = Form(default=""),
        openai_batch_size: int = Form(default=12),
        openai_max_concurrency: int = Form(default=2),
        openai_translation_style: str = Form(default="adult_natural"),
        openai_style_intensity: str = Form(default="medium"),
        openai_context_lines: int = Form(default=2),
        openai_glossary: str = Form(default=""),
        ollama_url: str = Form(default=""),
        ollama_model: str = Form(default=""),
        subtitle_api_token: str = Form(default=""),
    ) -> RedirectResponse:
        payload = {
            "whisper_model": whisper_model,
            "whisper_model_dir": whisper_model_dir,
            "whisper_device": whisper_device,
            "whisper_compute_type": whisper_compute_type,
            "subtitle_max_workers": subtitle_max_workers,
            "translation_max_workers": translation_max_workers,
            "subtitle_output_dir": subtitle_output_dir,
            "subtitle_path_map": subtitle_path_map,
            "default_translate_backend": default_translate_backend,
            "google_translate_url": google_translate_url,
            "deepl_api_url": deepl_api_url,
            "deepl_api_key": deepl_api_key,
            "openai_base_url": openai_base_url,
            "openai_api_key": openai_api_key,
            "openai_model": openai_model,
            "openai_batch_size": openai_batch_size,
            "openai_max_concurrency": openai_max_concurrency,
            "openai_translation_style": openai_translation_style,
            "openai_style_intensity": openai_style_intensity,
            "openai_context_lines": openai_context_lines,
            "openai_glossary": openai_glossary,
            "ollama_url": ollama_url,
            "ollama_model": ollama_model,
            "subtitle_api_token": subtitle_api_token,
        }
        save_console_compute_config(payload)
        if remote.backend_url():
            remote.remote_post_json("/api/compute/settings", payload)
        else:
            self.compute_config.save_local_compute_settings(payload)
        return RedirectResponse("/subtitles", status_code=303)

    def save_subtitle_connection(
        self,
        subtitle_backend_url: str = Form(default=""),
        subtitle_backend_token: str = Form(default=""),
    ) -> RedirectResponse:
        save_console_compute_config(
            {
                "subtitle_backend_url": subtitle_backend_url,
                "subtitle_backend_token": subtitle_backend_token,
            }
        )
        return RedirectResponse("/subtitles", status_code=303)

    def api_subtitle_console(self) -> dict[str, object]:
        return self.subtitle_status.subtitle_console_payload()

    async def api_save_subtitle_connection(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="连接配置格式不正确")
        _, _, data_dir = settings()
        current_config = load_compute_config(data_dir)
        token = str(payload.get("subtitle_backend_token", "")).strip()
        if is_secret_placeholder(token):
            token = str(current_config.get("subtitle_backend_token", ""))
        save_console_compute_config(
            {
                "subtitle_backend_url": str(payload.get("subtitle_backend_url", "")).strip(),
                "subtitle_backend_token": token,
            }
        )
        synced = False
        sync_warning = ""
        remote_settings: dict[str, Any] | None = None
        if remote.backend_url():
            try:
                remote_settings = sync_remote_compute_settings()
                synced = True
            except HTTPException as exc:
                sync_warning = f"算力端连接已保存，但控制端配置暂未同步: {exc.detail}"
        saved_token = str(load_compute_config(data_dir).get("subtitle_backend_token", ""))
        return {
            "status": "ok",
            "settings_synced": synced,
            "sync_warning": sync_warning,
            "remote_settings": redact_secret_response(remote.remote_settings),
            "connection": {
                "subtitle_backend_url": remote.backend_url(),
                "subtitle_backend_token": SECRET_PLACEHOLDER if saved_token else "",
            },
            "backend_status": self.subtitle_status.subtitle_backend_status(),
        }

    async def api_save_subtitle_settings(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="算力端设置格式不正确")
        current_config = load_compute_config(settings()[2])
        payload = restore_secret_placeholders(payload, current_config)
        try:
            ensure_translation_settings_valid(payload, current_config)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        save_console_compute_config(payload)
        if remote.backend_url():
            try:
                result = remote.remote_post_json("/api/compute/settings", remote_compute_settings_payload(payload))
            except HTTPException as exc:
                return {
                    "status": "saved",
                    "synced": False,
                    "warning": "\u8bbe\u7f6e\u5df2\u4fdd\u5b58\u5230\u63a7\u5236\u53f0\uff0c\u4f46\u7b97\u529b\u7aef\u6682\u65f6\u65e0\u6cd5\u8fde\u63a5\uff0c\u5f85\u5728\u7ebf\u540e\u518d\u6b21\u4fdd\u5b58\u5373\u53ef\u540c\u6b65\u3002" + str(exc.detail),
                    "settings": console_settings_payload(),
                    "backend_status": offline_backend_status(str(exc.detail)),
                }
            return {
                "status": "ok",
                "synced": True,
                "remote": redact_secret_response(result),
                "settings": redact_secret_settings(overlay_saved_console_settings(result.get("settings"), load_compute_config(settings()[2]))),
                "backend_status": self.subtitle_status.subtitle_backend_status(),
            }
        result = self.compute_config.save_local_compute_settings(payload)
        service = self.subtitle_runtime.get_subtitle_service()
        _, _, data_dir = settings()
        return {
            **result,
            "settings": redact_secret_settings(compute_settings_payload(service.settings, load_compute_config(data_dir))),
            "backend_status": self.subtitle_status.subtitle_backend_status(),
        }

    def test_subtitle_backend(
        self,
        subtitle_backend_url: str = Form(default=""),
        subtitle_backend_token: str = Form(default=""),
    ) -> dict[str, object]:
        target = subtitle_backend_url.strip().rstrip("/")
        if not target:
            raise HTTPException(status_code=400, detail="请先填写 Windows 算力端地址")
        token = subtitle_backend_token.strip()
        if is_secret_placeholder(token):
            _, _, data_dir = settings()
            token = str(load_compute_config(data_dir).get("subtitle_backend_token", "")).strip()
        headers = {"X-API-Key": token} if token else {}
        try:
            with remote.remote_http_client(timeout=8.0) as client:
                response = client.get(f"{target}/api/subtitle/node/status", headers=headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise HTTPException(
                    status_code=401,
                    detail="算力端已找到，但尚未配对。请填写 Worker 概览页显示的六位配对码。",
                ) from exc
            raise HTTPException(status_code=exc.response.status_code, detail=f"算力端返回错误: {exc.response.text}") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"无法连接算力端: {exc}") from exc
        return {
            "status": "ok",
            "online": True,
            "backend_url": target,
            "hardware": payload.get("hardware"),
            "settings": payload.get("settings"),
            "jobs": payload.get("jobs"),
        }

    def register_pages(self, app: FastAPI) -> None:
        app.add_api_route("/terminal", self.terminal_console, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route("/terminal/settings", self.save_terminal_settings, methods=["POST"])
        app.add_api_route("/subtitles", self.subtitles, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route("/subtitles/compare", self.subtitle_compare_page, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route("/subtitles/assets/{asset_path:path}", self.subtitle_frontend_asset, methods=["GET"])
        app.add_api_route("/subtitles/backend/settings", self.save_subtitle_backend_settings, methods=["POST"])
        app.add_api_route("/subtitles/connection", self.save_subtitle_connection, methods=["POST"])
        app.add_api_route("/api/subtitle/console", self.api_subtitle_console, methods=["GET"])

    def register_settings(self, app: FastAPI) -> None:
        app.add_api_route("/api/subtitle/connection", self.api_save_subtitle_connection, methods=["POST"])
        app.add_api_route("/api/subtitle/settings", self.api_save_subtitle_settings, methods=["POST"])

    def register_connection_test(self, app: FastAPI) -> None:
        app.add_api_route("/api/subtitle/backend/test", self.test_subtitle_backend, methods=["POST"])
