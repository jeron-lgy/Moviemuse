"""WeCom credentials, messages, channels and menu requests."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ..dependencies import ControllerServices


wechat_token_lock = threading.RLock()
wechat_token_cache: dict[str, dict[str, Any]] = {}


def wechat_http_client(config: dict[str, Any], timeout: float = 12) -> httpx.Client:
    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
    http_proxy = str(config.get("http_proxy") or "").strip()
    if http_proxy:
        kwargs["proxy"] = http_proxy
    return httpx.Client(**kwargs)


def wechat_api_url(config: dict[str, Any], path: str) -> str:
    api_base = str(config.get("proxy") or "").strip().rstrip("/")
    if api_base:
        return f"{api_base}{path}"
    return f"https://qyapi.weixin.qq.com{path}"


def wechat_access_token(config: dict[str, Any]) -> str:
    corp_id = str(config.get("corp_id") or "").strip()
    corp_secret = str(config.get("corp_secret") or "").strip()
    if not corp_id or not corp_secret:
        raise RuntimeError("未配置企业微信 CorpID 或 Secret")
    cache_key = hashlib.sha256(f"{corp_id}:{corp_secret}".encode("utf-8")).hexdigest()
    now = time.time()
    with wechat_token_lock:
        cached = wechat_token_cache.get(cache_key)
        if cached and str(cached.get("token") or "") and float(cached.get("expires_at") or 0) > now + 120:
            return str(cached["token"])
    with wechat_http_client(config) as client:
        resp = client.get(wechat_api_url(config, "/cgi-bin/gettoken"), params={"corpid": corp_id, "corpsecret": corp_secret})
        resp.raise_for_status()
        payload = resp.json()
    if int(payload.get("errcode") or 0) != 0:
        raise RuntimeError(str(payload.get("errmsg") or payload))
    token = str(payload.get("access_token") or "")
    expires_in = int(payload.get("expires_in") or 7200)
    with wechat_token_lock:
        wechat_token_cache[cache_key] = {"token": token, "expires_at": now + expires_in}
    return token


def send_wechat_work_payload(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, object]:
    token = wechat_access_token(config)
    with wechat_http_client(config) as client:
        resp = client.post(
            wechat_api_url(config, "/cgi-bin/message/send"),
            params={"access_token": token},
            json=payload,
        )
        resp.raise_for_status()
        result = resp.json()
    if int(result.get("errcode") or 0) != 0:
        return {"status": "error", "message": str(result.get("errmsg") or result)}
    return {"status": "ok", "message": "企业微信通知已发送", "detail": result}


def send_wechat_work_text(config: dict[str, Any], touser: str, content: str) -> dict[str, object]:
    payload = {
        "touser": str(touser or "").strip() or str(config.get("touser") or "@all"),
        "msgtype": "text",
        "agentid": int(str(config.get("agent_id") or "0") or 0),
        "text": {"content": content[:2048]},
        "safe": 0,
    }
    return send_wechat_work_payload(config, payload)


def wechat_work_configured(config: dict[str, Any], *, callback: bool = False) -> bool:
    required = ("corp_id", "corp_secret", "agent_id")
    if callback:
        required = (*required, "token", "aes_key")
    return all(str(config.get(key) or "").strip() for key in required)


def create_wechat_work_menu(config: dict[str, Any]) -> dict[str, object]:
    token = wechat_access_token(config)
    agent_id = str(config.get("agent_id") or "").strip()
    menu = {
        "button": [
            {"type": "click", "name": "下载", "key": "MM_REFRESH_SUBSCRIPTIONS"},
            {"type": "click", "name": "最新", "key": "MM_REFRESH_ACTRESS"},
            {"type": "click", "name": "帮助", "key": "MM_HELP"},
        ]
    }
    with wechat_http_client(config) as client:
        resp = client.post(
            wechat_api_url(config, "/cgi-bin/menu/create"),
            params={"access_token": token, "agentid": agent_id},
            json=menu,
        )
        resp.raise_for_status()
        result = resp.json()
    if int(result.get("errcode") or 0) != 0:
        return {"status": "error", "message": str(result.get("errmsg") or result)}
    return {"status": "ok", "message": "企业微信应用菜单已创建", "menu": menu}


@dataclass
class WeChatClient:
    services: ControllerServices

    def wechat_work_channels(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        notifications = self.services.system_settings().get().get("notifications", {})
        channels = notifications.get("channels") if isinstance(notifications, dict) else []
        result: list[dict[str, Any]] = []
        for channel in channels if isinstance(channels, list) else []:
            if not isinstance(channel, dict) or str(channel.get("type") or "") != "wechat_work":
                continue
            if enabled_only and not channel.get("enabled"):
                continue
            result.append(channel)
        return result

    def first_wechat_work_channel(self, *, callback: bool = False) -> dict[str, Any] | None:
        for channel in self.wechat_work_channels(enabled_only=True):
            config = channel.get("config") if isinstance(channel.get("config"), dict) else {}
            if wechat_work_configured(config, callback=callback):
                return channel
        return None
