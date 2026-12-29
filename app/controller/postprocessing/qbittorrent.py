"""Authenticate qBittorrent requests and apply download categories and tags."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable

import httpx

from ..dependencies import ControllerServices
from ..torrents import torrent_info_hash


def add_reply(text, expected=""):
    """Classify one qB add. Never pass response bodies to errors or subscription cards."""
    raw = text.strip()
    if raw.lower() in {"ok.", "ok"}:
        return "accepted", ""
    if raw.lower() in {"fails.", "fails", "fail.", "fail"}:
        return "rejected", ""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return "unknown", ""
    if not isinstance(value, dict):
        return "unknown", ""
    counts = tuple(value.get(k) for k in ("success_count", "failure_count", "pending_count"))
    if any(type(n) is not int or n < 0 for n in counts):
        return "unknown", ""
    ids = value.get("added_torrent_ids", [])
    if counts == (0, 1, 0) and ids == []:
        return "rejected", ""
    if counts == (0, 0, 1) and ids == []:
        return "pending", ""
    if (counts != (1, 0, 0) or not isinstance(ids, list) or len(ids) != 1
            or not isinstance(ids[0], str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", ids[0])):
        return "conflict", ""
    digest = ids[0].lower()
    if expected and digest != expected.lower():
        return "conflict", ""
    return "accepted", digest


def historical_receipt(message):
    if not message or "added_torrent_ids" not in message or "{" not in message:
        return ""
    status, digest = add_reply(message[message.index("{"):])
    return digest if status == "accepted" else ""


def _require_possible_add(outcome):
    if outcome == "rejected":
        raise RuntimeError("qBittorrent 拒绝添加，请检查资源")
    if outcome == "conflict":
        raise RuntimeError("qBittorrent 回执与提交的种子不一致，已暂停，未重复添加")


def validate_standard_content(torrent_bytes, state):
    from ..media_paths import VIDEO_EXTENSIONS
    from ..subscriptions import trial
    from ..torrents import BencodeParser

    info = BencodeParser(torrent_bytes).parse()[b"info"]
    names = [b"/".join(f[b"path"]) for f in info[b"files"]] if b"files" in info else [info[b"name"]]
    movies = [n for n in names if n.lower().endswith((b".mp4", b".mkv"))]
    if info.get(b"private") != 1 or len(movies) != 1 or not trial.matches_title(
            state["av"], {"title": (info[b"name"] + b"/" + movies[0]).decode("utf8")}):
        raise ValueError("需要片号一致的私有单片 MP4/MKV 种子")
    if state.get("resident"):
        if any(part in (b"", b".", b"..") or b"\\" in part or b":" in part or b"/" in part
               for part in [info[b"name"]] + [p for f in info.get(b"files", []) for p in f[b"path"]]):
            raise ValueError("不安全的下载路径")
        if sum(PurePosixPath(n.decode("utf8")).suffix.lower() in VIDEO_EXTENSIONS for n in names) != 1:
            raise ValueError("只接受单一主片，拒绝多视频种子")
        if "-" not in state["av"] and not trial.matches_title(
                state["av"], {"title":PurePosixPath(movies[0].decode("utf8")).name}):
            raise ValueError("主视频与完整番号不匹配")
    return movies[0].decode("utf8")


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

    def add_new_trial(self, torrent_bytes, config, state, task_id):
        from ..subscriptions import trial

        endpoint = config.get("url", trial.QB).rstrip("/")
        digest = torrent_info_hash(torrent_bytes)
        if not digest or digest in state["excluded_hashes"] or self.services.postprocess().get_qb_torrent(digest):
            raise ValueError("种子无有效哈希或已有任务，未推送")

        def add(client, method):
            if state["phase"] != "checking":
                raise RuntimeError("单片任务已提交，禁止重复推送")
            response = client.get(endpoint + "/api/v2/torrents/info", params={"hashes": digest})
            response.raise_for_status()
            if response.json() != []:
                raise ValueError("qB 已有此种子，未接管或修改旧任务，请选择其他番号")
            if state.get("standard"):
                validate_standard_content(torrent_bytes, state)
                cats = client.get(endpoint + "/api/v2/torrents/categories").raise_for_status().json()
                if cats.get("moviemuse-new", {}).get("savePath") != "/media/moviemuse/downloads":
                    raise ValueError("标准分类未就绪")
                if state.get("resident"):
                    from ..subscriptions import resident
                    if not resident.ready(state) or (state.get("automatic") and not resident.automatic()):
                        raise ValueError("订阅已暂停或任务已变化")
                    if state.get("upgrade"):
                        from ..subscriptions.upgrades import policy_for
                        policy_for(state)
                        if manual := state["upgrade"].get("manual"):
                            from ..subscriptions.manual_wash import verify_anchor
                            verify_anchor(self.services, manual)
                    if os.path.lexists(config["save_path"]):
                        raise ValueError("待下载目录已存在")
            trial.update(state, "adding", task=task_id, hash=digest, started=time.time(), message="正在添加新种子")
            response = client.post(endpoint + "/api/v2/torrents/add", data={
                "category": config["category"], "savepath": config["save_path"],
                **({"tags": config["tags"]} if not state.get("standard") and config.get("tags") else {}),
                "autoTMM": "false", "stopped": "false", "skip_checking": "false",
            }, files={"torrents": ("subscription.torrent", torrent_bytes, "application/x-bittorrent")})
            response.raise_for_status()
            outcome, _ = add_reply(response.text, digest)
            _require_possible_add(outcome)
            if state.get("standard") or outcome != "accepted":
                # Never repeat an ambiguous POST or repair tags on an existing torrent.
                check = client.get(endpoint + "/api/v2/torrents/info", params={"hashes": digest})
                check.raise_for_status()
                rows = check.json()
                if not isinstance(rows, list) or len(rows) != 1:
                    raise RuntimeError("qB 未确认添加成功")
                trial.validate_torrent(rows[0], state)
            return {"hash": digest, "status": "ok", "message": "已发送到指定下载目录"}

        return self.with_qbittorrent_client(endpoint, config, add)

    def add_torrent_to_qbittorrent(self, torrent_bytes: bytes, filename: str, config: dict[str, Any]) -> dict[str, object]:
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            raise RuntimeError("开发副本只开放单片实测")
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

        submitted = False
        def operation(client: httpx.Client, _auth_method: str) -> dict[str, object]:
            nonlocal submitted
            if submitted:
                raise RuntimeError("qBittorrent 回执待核对，未重复添加")
            category_result = self.ensure_qb_category(client, base_url, config)
            if info_hash:
                existing = client.get(f"{base_url}/api/v2/torrents/info", params={"hashes": info_hash})
                existing.raise_for_status()
                items = existing.json()
                if items:
                    name = items[0].get("name") or filename
                    label_result = {"status": "skipped", "reason": "preexisting"}
                    return {
                        "status": "exists",
                        "message": f"qBittorrent 已存在: {name}",
                        "hash": info_hash,
                        "category_result": category_result,
                        "label_result": label_result,
                    }
            submitted = True
            resp = client.post(
                f"{base_url}/api/v2/torrents/add",
                data=data,
                files={"torrents": (filename or "mteam.torrent", torrent_bytes, "application/x-bittorrent")},
            )
            resp.raise_for_status()
            outcome, receipt = add_reply(resp.text, info_hash)
            _require_possible_add(outcome)
            if outcome != "accepted":
                # A delayed response can refer to an already accepted submission. GET only.
                if not info_hash:
                    raise RuntimeError("qBittorrent 回执待核对，未重复添加")
                items = client.get(f"{base_url}/api/v2/torrents/info",
                                   params={"hashes": info_hash}).raise_for_status().json()
                if (not isinstance(items, list) or len(items) != 1
                        or str(items[0].get("hash") or "").lower() != info_hash.lower()):
                    raise RuntimeError("qBittorrent 回执待核对，未重复添加")
            return {"status": "ok", "message": "已发送到 qBittorrent", "hash": info_hash or receipt,
                    "category_result": category_result, "label_result": {"status": "submitted"}}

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
                preview = os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1"
                with httpx.Client(timeout=timeout, follow_redirects=not preview, trust_env=not preview) as client:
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
