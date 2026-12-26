"""MTeam downloads, integration checks, qBittorrent options and logs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from fastapi import FastAPI, HTTPException, Request

from ..shared.log_service import AppLogService
from .dependencies import ControllerServices
from .jellyfin.library import get_jellyfin_libraries, get_jellyfin_user_id, jellyfin_auth_headers
from .mteam_service import download_mteam_torrent, search_mteam
from .postprocessing.qbittorrent import TorrentClient
from .subscriptions.trial import downloader
from .subscriptions import resident


@dataclass
class IntegrationAPI:
    services: ControllerServices
    torrent_client: TorrentClient
    logs: Callable[[], AppLogService]

    def api_search_mteam(self, q: str = "") -> dict[str, object]:
        if not q.strip():
            return {"enabled": False, "results": [], "message": "请输入关键词"}
        return search_mteam(q.strip(), self.services.system_settings().get())

    async def api_download_mteam(self, request: Request) -> dict[str, object]:
        if resident.production():
            raise HTTPException(409, "请通过标准库订阅并核对种子归属")
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            return {"status": "skipped", "message": "订阅预览模式已暂停实际下载"}
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求格式不正确")
        torrent_id = str(payload.get("id") or payload.get("torrent_id") or "").strip()
        title = str(payload.get("title") or "")
        if not torrent_id:
            raise HTTPException(status_code=400, detail="缺少 MTeam 种子 ID")
        settings_data = self.services.system_settings().get()
        self.services.log("info", "mteam", "手动下载 MTeam 资源", {"stage": "mteam_manual_download_start", "torrent_id": torrent_id, "title": title})
        try:
            torrent_bytes, filename = download_mteam_torrent(torrent_id, settings_data)
            result = self.torrent_client.add_torrent_to_qbittorrent(torrent_bytes, filename, settings_data.get("qbittorrent", {}))
            self.services.log("info", "qbittorrent", "MTeam 资源处理完成", {"stage": "mteam_manual_download_done", "torrent_id": torrent_id, "filename": filename, "status": result.get("status"), "message": result.get("message")})
            if str(result.get("status") or "") in {"ok", "exists", "sent"}:
                self.services.notify("torrent_sent", {
                    "status": result.get("status") or "sent",
                    "title": title or torrent_id,
                    "detail": f"手动 MTeam 资源已推送到 qBittorrent：{result.get('message') or ''}",
                    "torrent_id": torrent_id,
                    "torrent_title": title,
                    "qb_hash": result.get("hash", ""),
                })
            else:
                self.services.notify("task_failed", {
                    "status": result.get("status") or "failed",
                    "title": "手动 MTeam 下载失败",
                    "detail": str(result.get("message") or "qBittorrent 未接受种子"),
                    "torrent_id": torrent_id,
                    "torrent_title": title,
                })
                return {"status": "error", "message": result.get("message") or "qBittorrent 未接受种子"}
            return {"status": "ok", "message": result.get("message", "已发送到 qBittorrent")}
        except Exception as exc:
            self.services.log("error", "qbittorrent", "MTeam 资源下载失败", {"stage": "mteam_manual_download_error", "torrent_id": torrent_id, "error": str(exc)})
            self.services.notify("task_failed", {
                "status": "failed",
                "title": "手动 MTeam 下载失败",
                "detail": str(exc),
                "torrent_id": torrent_id,
                "torrent_title": title,
            })
            return {"status": "error", "message": str(exc)}

    def api_get_logs(self, limit: int = 200) -> dict[str, object]:
        return {"logs": self.logs().recent(max(1, min(limit, 1000)))}

    def api_test_integration(self, name: str) -> dict[str, object]:
        settings_data = self.services.system_settings().get()
        if name == "mteam":
            result = search_mteam("test", settings_data, limit=1)
            status = "ok" if result.get("connected") or result.get("results") else "error"
            if status == "ok":
                result = {**result, "message": "MTeam 连接成功"}
            self.services.log(status if status == "error" else "info", "mteam", "测试 MTeam 连接", {"status": status, "message": result.get("message", "")})
            return {"status": status, "detail": result}
        if name == "qbittorrent":
            return self.test_qbittorrent(downloader(settings_data.get("qbittorrent", {})))
        if name == "jellyfin":
            return self.test_jellyfin(settings_data.get("jellyfin", {}))
        raise HTTPException(status_code=404, detail="未知集成")

    def api_qbittorrent_options(self) -> dict[str, object]:
        settings_data = self.services.system_settings().get()
        return self.qbittorrent_options(downloader(settings_data.get("qbittorrent", {})))

    def qbittorrent_options(self, config: dict[str, Any]) -> dict[str, object]:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        if not base_url:
            return {"status": "error", "message": "未配置 qBittorrent Web UI 地址", "categories": [], "tags": []}
        try:
            def operation(client: httpx.Client, _auth_method: str) -> dict[str, object]:
                categories_resp = client.get(f"{base_url}/api/v2/torrents/categories")
                categories_resp.raise_for_status()
                tags_resp = client.get(f"{base_url}/api/v2/torrents/tags")
                tags_resp.raise_for_status()
                raw_categories = categories_resp.json()
                categories: list[str] = []
                if isinstance(raw_categories, dict):
                    categories = sorted(str(key) for key in raw_categories if str(key).strip())
                raw_tags = tags_resp.json()
                tags = sorted(str(item) for item in raw_tags if str(item).strip()) if isinstance(raw_tags, list) else []
                return {"status": "ok", "categories": categories, "tags": tags}
            return self.torrent_client.with_qbittorrent_client(base_url, config, operation, timeout=10)
        except Exception as exc:
            self.services.log("error", "qbittorrent", "读取 qBittorrent 分类/标签失败", {"stage": "qb_options_failed", "error": str(exc)})
            return {"status": "error", "message": str(exc), "categories": [], "tags": []}

    def test_qbittorrent(self, config: dict[str, Any]) -> dict[str, object]:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        if not base_url:
            return {"status": "error", "message": "未配置 qBittorrent Web UI 地址"}
        try:
            def operation(client: httpx.Client, auth_method: str) -> dict[str, object]:
                resp = client.get(f"{base_url}/api/v2/app/version")
                resp.raise_for_status()
                categories = client.get(f"{base_url}/api/v2/torrents/categories")
                categories.raise_for_status()
                category = str(config.get("category") or "")
                category_note = ""
                if category and category not in categories.json():
                    category_note = f"，分类 {category} 尚未创建"
                auth_label = {"api_key": "API Key", "password": "账号密码", "none": "免登录"}.get(auth_method, auth_method)
                message = f"qBittorrent {resp.text.strip()}（{auth_label}）{category_note}"
                self.services.log("info", "qbittorrent", "测试 qBittorrent 连接", {"message": message, "auth_method": auth_method})
                return {"status": "ok", "message": message}
            return self.torrent_client.with_qbittorrent_client(base_url, config, operation, timeout=10)
        except httpx.HTTPError as exc:
            message = f"qBittorrent 连接失败: {exc}"
            self.services.log("error", "qbittorrent", "测试 qBittorrent 连接失败", {"error": str(exc)})
            return {"status": "error", "message": message}
        except RuntimeError as exc:
            message = f"qBittorrent 连接失败: {exc}"
            self.services.log("error", "qbittorrent", "测试 qBittorrent 连接失败", {"error": str(exc)})
            return {"status": "error", "message": message}

    def test_jellyfin(self, config: dict[str, Any]) -> dict[str, object]:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        headers = jellyfin_auth_headers(config)
        if not base_url:
            return {"status": "error", "message": "未配置 Jellyfin 地址"}
        if not headers:
            return {"status": "error", "message": "未配置 Jellyfin API Key"}
        try:
            with httpx.Client(timeout=10, follow_redirects=True) as client:
                resp = client.get(f"{base_url}/System/Info", headers=headers)
                resp.raise_for_status()
                info = resp.json()
                name = info.get("ServerName") or info.get("LocalAddress") or "Jellyfin"
                version = info.get("Version") or ""
                user_name = str(config.get("username") or "").strip()
                if user_name:
                    user_id = get_jellyfin_user_id(config)
                    if not user_id:
                        message = f"Jellyfin 已连接，但未找到用户 {user_name}"
                        self.services.log("error", "jellyfin", "测试 Jellyfin 用户失败", {"username": user_name})
                        return {"status": "error", "message": message}
                library_note = ""
                library_id = str(config.get("library_id") or "").strip()
                if library_id:
                    libraries = get_jellyfin_libraries(config)
                    found = next((item for item in libraries if item.get("id") == library_id), None)
                    if not found:
                        message = f"Jellyfin 已连接，但未找到媒体库 {library_id}"
                        self.services.log("error", "jellyfin", "测试 Jellyfin 媒体库失败", {"library_id": library_id})
                        return {"status": "error", "message": message}
                    library_note = f" / 媒体库: {found.get('name')}"
                message = f"{name} {version}{library_note}".strip()
                self.services.log("info", "jellyfin", "测试 Jellyfin 连接", {"message": message})
                return {"status": "ok", "message": message}
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 401:
                message = "Jellyfin 地址可访问，但 API Key 未授权或已失效（401）。请在 Jellyfin 后台重新生成 API Key 后保存。"
            else:
                message = f"Jellyfin 连接失败: HTTP {status_code}"
            self.services.log("error", "jellyfin", "测试 Jellyfin 连接失败", {"status_code": status_code, "error": str(exc)})
            return {"status": "error", "message": message}
        except (httpx.HTTPError, ValueError) as exc:
            message = f"Jellyfin 连接失败: {exc}"
            self.services.log("error", "jellyfin", "测试 Jellyfin 连接失败", {"error": str(exc)})
            return {"status": "error", "message": message}

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/mteam/search", self.api_search_mteam, methods=["GET"])
        app.add_api_route("/api/mteam/download", self.api_download_mteam, methods=["POST"])
        app.add_api_route("/api/logs", self.api_get_logs, methods=["GET"])
        app.add_api_route("/api/integrations/test/{name}", self.api_test_integration, methods=["POST"])
        app.add_api_route("/api/integrations/qbittorrent/options", self.api_qbittorrent_options, methods=["GET"])
