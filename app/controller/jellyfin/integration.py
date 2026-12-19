"""Resolve Jellyfin media and send subtitle or transcode jobs."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from ...shared.access import require_subtitle_token
from ...shared.ffmpeg import build_ffmpeg_preview, normalize_transcode_settings_payload
from ..catalog import canonical_av_id
from ..dependencies import ComputeGateway, ControllerServices
from ..media_paths import normalize_media_path
from ..path_mapping import rewrite_proxy_path
from ..postprocessing.media import MediaProducts, build_postprocess_output_path
from ..scanner import detect_catalog_number
from .library import get_jellyfin_user_id


class JellyfinIntegrationRequest(BaseModel):
    item_id: str = Field(default="", description="Jellyfin 媒体 item id")
    media_source_id: str = Field(default="", description="Jellyfin MediaSource id；为空使用第一个带路径的 source")
    title: str = Field(default="", description="当前页面标题，作为任务名回退")
    path: str = Field(default="", description="可选直接传入的媒体路径；正常由后端向 Jellyfin 查询")
    target_codec: str | None = Field(default=None, description="转码目标编码；为空使用后处理设置")


def jellyfin_auth_headers(config: dict[str, Any]) -> dict[str, str]:
    api_key = str(config.get("api_key") or "").strip()
    return {"X-Emby-Token": api_key} if api_key else {}


def jellyfin_media_source(item: dict[str, Any], media_source_id: str = "") -> dict[str, Any]:
    sources = item.get("MediaSources") if isinstance(item.get("MediaSources"), list) else []
    wanted = str(media_source_id or "").strip()
    if wanted:
        for source in sources:
            if isinstance(source, dict) and str(source.get("Id") or "") == wanted:
                return source
    for source in sources:
        if isinstance(source, dict) and str(source.get("Path") or "").strip():
            return source
    return sources[0] if sources and isinstance(sources[0], dict) else {}


def jellyfin_source_resolution(source: dict[str, Any]) -> str:
    streams = source.get("MediaStreams") if isinstance(source.get("MediaStreams"), list) else []
    video = next((item for item in streams if isinstance(item, dict) and str(item.get("Type") or "").lower() == "video"), {})
    width = int(video.get("Width") or source.get("Width") or 0) if isinstance(video, dict) else int(source.get("Width") or 0)
    height = int(video.get("Height") or source.get("Height") or 0) if isinstance(video, dict) else int(source.get("Height") or 0)
    if width and height:
        return f"{width}x{height}"
    return ""


def jellyfin_task_av_id(resolved: dict[str, Any]) -> str:
    for candidate in (resolved.get("title"), resolved.get("path")):
        detected = detect_catalog_number(str(candidate or ""))
        if detected:
            return canonical_av_id(detected)
    item_id = re.sub(r"[^A-Za-z0-9]+", "", str(resolved.get("item_id") or ""))[:12].upper()
    return f"JELLYFIN-{item_id or uuid.uuid4().hex[:8].upper()}"


@dataclass
class JellyfinIntegration:
    services: ControllerServices
    media_products: MediaProducts
    compute: ComputeGateway

    def jellyfin_config(self) -> dict[str, Any]:
        settings_data = self.services.system_settings().get()
        config = settings_data.get("jellyfin", {})
        return config if isinstance(config, dict) else {}

    def fetch_jellyfin_item(self, item_id: str, config: dict[str, Any]) -> dict[str, Any]:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        api_key = str(config.get("api_key") or "").strip()
        clean_item_id = str(item_id or "").strip()
        if not base_url:
            raise HTTPException(status_code=400, detail="未配置 Jellyfin 地址")
        if not api_key:
            raise HTTPException(status_code=400, detail="未配置 Jellyfin API Key")
        if not clean_item_id:
            raise HTTPException(status_code=400, detail="缺少 Jellyfin item id")
        user_id = get_jellyfin_user_id(config)
        paths = [f"/Users/{user_id}/Items/{clean_item_id}"] if user_id else []
        paths.append(f"/Items/{clean_item_id}")
        params = {"Fields": "Path,People,MediaSources,MediaStreams,ProviderIds,Overview"}
        last_error = ""
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            for path in paths:
                try:
                    response = client.get(f"{base_url}{path}", headers=jellyfin_auth_headers(config), params=params)
                    if response.status_code == 404:
                        last_error = "Jellyfin 未找到该媒体"
                        continue
                    response.raise_for_status()
                    data = response.json()
                    if isinstance(data, dict):
                        return data
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code == 401:
                        raise HTTPException(status_code=502, detail="Jellyfin API Key 未授权或已失效") from exc
                    last_error = f"Jellyfin 返回 HTTP {status_code}"
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = str(exc)
        raise HTTPException(status_code=404, detail=last_error or "Jellyfin 媒体解析失败")

    def jellyfin_subscription_match(self, payload: JellyfinIntegrationRequest) -> dict[str, Any] | None:
        item_id = str(payload.item_id or "").strip()
        title = str(payload.title or "").strip()
        path = str(payload.path or "").strip()
        detected_av_id = canonical_av_id(detect_catalog_number(title or path))
        for av in self.services.subscriptions().get_subscribed_av():
            av_id = canonical_av_id(av.get("id") or "")
            jellyfin_item_id = str(av.get("jellyfin_item_id") or "").strip()
            jellyfin_path = str(av.get("jellyfin_path") or "").strip()
            wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
            wash_item_id = str(wash.get("new_jellyfin_item_id") or "").strip()
            wash_path = str(wash.get("new_path") or "").strip()
            matched_by = ""
            if item_id and item_id in {jellyfin_item_id, wash_item_id}:
                matched_by = "item_id"
            elif path and any(normalize_media_path(path) == normalize_media_path(candidate) for candidate in (jellyfin_path, wash_path) if candidate):
                matched_by = "path"
            elif detected_av_id and detected_av_id == av_id and jellyfin_path:
                matched_by = "av_id"
            if not matched_by:
                continue
            resolved_path = wash_path if item_id and item_id == wash_item_id and wash_path else jellyfin_path or wash_path
            if not resolved_path:
                continue
            return {
                "status": "ok",
                "source": "subscription_db",
                "matched_by": matched_by,
                "item_id": jellyfin_item_id or wash_item_id or item_id,
                "media_source_id": str(payload.media_source_id or ""),
                "title": str(av.get("title") or payload.title or Path(resolved_path).stem),
                "path": resolved_path,
                "size": 0,
                "resolution": "",
                "type": "Movie",
                "av_id": av_id,
                "library_status": str(av.get("library_status") or av.get("status") or ""),
            }
        return None

    def resolve_jellyfin_media(self, payload: JellyfinIntegrationRequest) -> dict[str, Any]:
        config = self.jellyfin_config()
        direct_path = str(payload.path or "").strip()
        if direct_path:
            title = str(payload.title or Path(direct_path).stem).strip()
            return {
                "status": "ok",
                "source": "provided_path",
                "item_id": str(payload.item_id or ""),
                "media_source_id": str(payload.media_source_id or ""),
                "title": title,
                "path": direct_path,
                "size": 0,
                "resolution": "",
            }

        subscription_match = self.jellyfin_subscription_match(payload)
        if subscription_match:
            return subscription_match

        item = self.fetch_jellyfin_item(payload.item_id, config)
        source = jellyfin_media_source(item, payload.media_source_id)
        path = str(source.get("Path") or item.get("Path") or "").strip()
        title = str(payload.title or item.get("Name") or item.get("OriginalTitle") or "").strip()
        if not path:
            raise HTTPException(status_code=404, detail="Jellyfin 返回的媒体没有可用文件路径")
        return {
            "status": "ok",
            "source": "jellyfin",
            "item_id": str(item.get("Id") or payload.item_id or ""),
            "media_source_id": str(source.get("Id") or payload.media_source_id or ""),
            "title": title or Path(path).stem,
            "path": path,
            "size": int(source.get("Size") or 0),
            "resolution": jellyfin_source_resolution(source),
            "type": str(item.get("Type") or ""),
        }

    def submit_jellyfin_transcode_job(self, resolved: dict[str, Any], target_codec: str | None = None) -> dict[str, object]:
        path = str(resolved.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=400, detail="缺少媒体文件路径")
        post_settings = self.services.postprocess().get_settings()
        av_id = jellyfin_task_av_id(resolved)
        transcode_settings = normalize_transcode_settings_payload({
            **post_settings,
            "target_codec": target_codec or post_settings.get("target_codec"),
        })
        task_like = {
            "id": uuid.uuid4().hex,
            "av_id": av_id,
            "task_type": "jellyfin",
            "input_path": path,
        }
        output_path = self.media_products.avoid_output_conflict(build_postprocess_output_path(task_like, post_settings), str(task_like["id"]))
        job_payload_data = {
            "task_id": str(task_like["id"]),
            "av_id": av_id,
            "input_path": rewrite_proxy_path(path) if self.compute.backend_url() else path,
            "output_path": rewrite_proxy_path(output_path) if self.compute.backend_url() else output_path,
            "console_input_path": path,
            "console_output_path": output_path,
            "target_codec": transcode_settings.get("target_codec"),
            "target_encoder": transcode_settings.get("target_encoder"),
            "crf": transcode_settings.get("crf"),
            "preset": transcode_settings.get("preset"),
            "preset_flag": transcode_settings.get("preset_flag"),
            "ffmpeg_mode": transcode_settings.get("ffmpeg_mode"),
            "ffmpeg_standard_enabled": transcode_settings.get("ffmpeg_standard_enabled"),
            "ffmpeg_custom_enabled": transcode_settings.get("ffmpeg_custom_enabled"),
            "ffmpeg_custom_template": transcode_settings.get("ffmpeg_custom_template"),
            "ffmpeg_standard_command": build_ffmpeg_preview(transcode_settings),
            "source": "jellyfin",
            "jellyfin_item_id": resolved.get("item_id", ""),
            "jellyfin_title": resolved.get("title", ""),
        }
        if self.compute.backend_url():
            result = self.compute.post("/api/transcode/jobs", job_payload_data, timeout=60)
            job = result.get("job") if isinstance(result.get("job"), dict) else result
            job_id = str(result.get("job_id") or (job.get("id") if isinstance(job, dict) else ""))
        else:
            job = self.compute.create_transcode(job_payload_data)
            job_id = str(job.get("id") or "")
            result = {"status": "queued", "job_id": job_id, "job": job}
        return {
            "status": "queued",
            "job_id": job_id,
            "av_id": av_id,
            "input_path": path,
            "output_path": output_path,
            "resolved": resolved,
            "result": result,
        }

    def api_integration_jellyfin_resolve(self, payload: JellyfinIntegrationRequest) -> dict[str, object]:
        return {"status": "ok", "media": self.resolve_jellyfin_media(payload)}

    def api_integration_jellyfin_subtitle(self, payload: JellyfinIntegrationRequest) -> dict[str, object]:
        media = self.resolve_jellyfin_media(payload)
        path = str(media.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=400, detail="缺少媒体文件路径")
        job = self.compute.submit_subtitle(path)
        return {
            "status": "queued",
            "media": media,
            "job_id": str(job.get("id") or job.get("job_id") or ""),
            "job": job,
        }

    def api_integration_jellyfin_transcode(self, payload: JellyfinIntegrationRequest) -> dict[str, object]:
        media = self.resolve_jellyfin_media(payload)
        return self.submit_jellyfin_transcode_job(media, payload.target_codec)

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route(
            "/api/integrations/jellyfin/resolve", self.api_integration_jellyfin_resolve,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/integrations/jellyfin/subtitle", self.api_integration_jellyfin_subtitle,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
        app.add_api_route(
            "/api/integrations/jellyfin/transcode", self.api_integration_jellyfin_transcode,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
