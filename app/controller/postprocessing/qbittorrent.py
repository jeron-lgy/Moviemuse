"""Authenticate qBittorrent requests and apply download categories and tags."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import httpx

from ..dependencies import ControllerServices
from ..torrents import torrent_info_hash


def ensure_qb_torrent_labels(client: httpx.Client, base_url: str, torrent_hash: str, config: dict[str, Any]) -> dict[str, Any]:
    if not torrent_hash:
        return {"status": "skipped", "reason": "missing_hash"}
    result: dict[str, Any] = {"status": "ok"}
    category = str(config.get("category") or "").strip()
    tags = str(config.get("tags") or "").strip()
    if category:
        response = client.post(
            f"{base_url}/api/v2/torrents/setCategory",
            data={"hashes": torrent_hash, "category": category},
        )
        response.raise_for_status()
        result["category"] = category
    if tags:
        response = client.post(
            f"{base_url}/api/v2/torrents/addTags",
            data={"hashes": torrent_hash, "tags": tags},
        )
        response.raise_for_status()
        result["tags"] = tags
    if "category" not in result and "tags" not in result:
        result["status"] = "skipped"
        result["reason"] = "no_category_or_tags"
    return result


def qb_auth_methods(config: dict[str, Any]) -> list[str]:
    methods: list[str] = []
    if str(config.get("api_key") or "").strip():
        methods.append("api_key")
    if str(config.get("username") or "").strip() or str(config.get("password") or ""):
        methods.append("password")
    if not methods:
        methods.append("none")
    return methods


def qb_auth_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {401, 403}
    text = str(exc).lower()
    return "forbidden" in text or "unauthorized" in text or "login failed" in text


def qb_torrent_files(client: httpx.Client, base_url: str, torrent_hash: str) -> list[dict[str, Any]]:
    try:
        resp = client.get(f"{base_url}/api/v2/torrents/files", params={"hash": torrent_hash})
        resp.raise_for_status()
        files = resp.json()
        return files if isinstance(files, list) else []
    except Exception:
        return []


@dataclass(frozen=True)
class TorrentClient:
    services: ControllerServices

    def add_torrent_to_qbittorrent(self, torrent_bytes: bytes, filename: str, config: dict[str, Any]) -> dict[str, object]:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        if not base_url:
            raise RuntimeError("未配置 qBittorrent Web UI 地址")
        info_hash = torrent_info_hash(torrent_bytes)
        data: dict[str, str] = {}
        if config.get("save_path"):
            data["savepath"] = str(config.get("save_path") or "")
        if config.get("category"):
            data["category"] = str(config.get("category") or "")
        if config.get("tags"):
            data["tags"] = str(config.get("tags") or "")

        def operation(client: httpx.Client, _auth_method: str) -> dict[str, object]:
            category_result = self.ensure_qb_category(client, base_url, config)
            if info_hash:
                existing = client.get(f"{base_url}/api/v2/torrents/info", params={"hashes": info_hash})
                existing.raise_for_status()
                items = existing.json()
                if items:
                    name = items[0].get("name") or filename
                    label_result = ensure_qb_torrent_labels(client, base_url, info_hash, config)
                    return {
                        "status": "exists",
                        "message": f"qBittorrent 已存在: {name}",
                        "hash": info_hash,
                        "category_result": category_result,
                        "label_result": label_result,
                    }
            resp = client.post(
                f"{base_url}/api/v2/torrents/add",
                data=data,
                files={"torrents": (filename or "mteam.torrent", torrent_bytes, "application/x-bittorrent")},
            )
            resp.raise_for_status()
            text = resp.text.strip()
            if text and text.lower() not in ("ok.", "ok"):
                if info_hash:
                    existing = client.get(f"{base_url}/api/v2/torrents/info", params={"hashes": info_hash})
                    existing.raise_for_status()
                    items = existing.json()
                    if items:
                        name = items[0].get("name") or filename
                        label_result = ensure_qb_torrent_labels(client, base_url, info_hash, config)
                        return {
                            "status": "exists",
                            "message": f"qBittorrent 已存在: {name}",
                            "hash": info_hash,
                            "category_result": category_result,
                            "label_result": label_result,
                        }
                raise RuntimeError(f"qBittorrent 添加失败: {text}")
            label_result = ensure_qb_torrent_labels(client, base_url, info_hash, config) if info_hash else {"status": "skipped"}
            return {"status": "ok", "message": "已发送到 qBittorrent", "hash": info_hash, "category_result": category_result, "label_result": label_result}

        return self.with_qbittorrent_client(base_url, config, operation, timeout=30)

    def ensure_qb_category(self, client: httpx.Client, base_url: str, config: dict[str, Any]) -> dict[str, Any]:
        category = str(config.get("category") or "").strip()
        if not category:
            return {"status": "skipped", "reason": "no_category"}
        save_path = str(config.get("save_path") or "").strip()
        try:
            response = client.get(f"{base_url}/api/v2/torrents/categories")
            response.raise_for_status()
            categories = response.json()
            if isinstance(categories, dict) and category in categories:
                return {"status": "exists", "category": category}
        except Exception as exc:
            self.services.log("info", "qbittorrent", "读取 qBittorrent 分类列表失败，继续尝试创建分类", {
                "stage": "qb_category_list_failed",
                "category": category,
                "error": str(exc),
            })
        response = client.post(
            f"{base_url}/api/v2/torrents/createCategory",
            data={"category": category, "savePath": save_path},
        )
        if response.status_code in {400, 409}:
            text = response.text.strip()
            if "exist" in text.lower() or "already" in text.lower() or "exists" in text.lower():
                return {"status": "exists", "category": category, "message": text}
        response.raise_for_status()
        return {"status": "created", "category": category, "save_path": save_path}

    def apply_qbittorrent_auth(self, client: httpx.Client, base_url: str, config: dict[str, Any], method: str) -> None:
        if method == "api_key":
            api_key = str(config.get("api_key") or "").strip()
            if api_key:
                client.headers["Authorization"] = f"Bearer {api_key}"
            return
        if method == "password":
            username = str(config.get("username") or "")
            password = str(config.get("password") or "")
            login = client.post(f"{base_url}/api/v2/auth/login", data={"username": username, "password": password})
            login.raise_for_status()
            login_text = login.text.strip()
            if login_text and "Ok." not in login_text:
                if any(token in login_text.lower() for token in ("fail", "forbidden", "unauthorized", "denied")):
                    raise RuntimeError(f"qBittorrent 账号密码登录失败: {login_text[:120]}")
                self.services.log("info", "qbittorrent", "qBittorrent 登录返回非标准文本，继续尝试请求", {
                    "stage": "qb_login_nonstandard",
                    "response": login_text[:120],
                })

    def with_qbittorrent_client(
        self,
        base_url: str,
        config: dict[str, Any],
        operation: Callable[[httpx.Client, str], Any],
        *,
        timeout: float = 30,
    ) -> Any:
        methods = qb_auth_methods(config)
        last_exc: Exception | None = None
        for index, method in enumerate(methods):
            try:
                with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                    self.apply_qbittorrent_auth(client, base_url, config, method)
                    return operation(client, method)
            except Exception as exc:
                last_exc = exc
                if index >= len(methods) - 1 or not qb_auth_error(exc):
                    raise
                self.services.log("info", "qbittorrent", "qBittorrent 认证方式失败，切换下一种方式", {
                    "stage": "qb_auth_fallback",
                    "method": method,
                    "next_method": methods[index + 1],
                    "error": str(exc),
                })
        if last_exc:
            raise last_exc
        raise RuntimeError("qBittorrent 请求未执行")
