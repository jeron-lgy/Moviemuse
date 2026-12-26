"""Render and deliver notification events and test messages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from ...shared.runtime import local_time_text
from ..dependencies import ControllerServices
from ..notifications import (
    NOTIFICATION_EVENTS,
    default_notification_template,
    notification_detail,
    notification_event_name,
    notification_recently_sent,
    notification_safe_text,
    notification_template_looks_broken,
    render_notification_template,
    wechat_work_message_payload,
)
from .wechat_client import send_wechat_work_payload, wechat_work_configured


def send_notification_channel_message(
    channel_config: dict[str, Any],
    title: str,
    message: str,
    *,
    event_key: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, object]:
    channel_type = str(channel_config.get("type") or "").strip().lower()
    config = channel_config.get("config") if isinstance(channel_config.get("config"), dict) else channel_config
    if channel_type == "serverchan":
        send_key = str(config.get("send_key") or "").strip()
        if not send_key:
            return {"status": "error", "message": "未配置 Server 酱 SendKey"}
        try:
            with httpx.Client(timeout=12, follow_redirects=True) as client:
                resp = client.post(f"https://sctapi.ftqq.com/{send_key}.send", data={"title": title, "desp": message})
                resp.raise_for_status()
                return {"status": "ok", "message": "Server 酱通知已发送"}
        except httpx.HTTPError as exc:
            return {"status": "error", "message": f"Server 酱发送失败: {exc}"}
    if channel_type == "gotify":
        base_url = str(config.get("url") or "").strip().rstrip("/")
        token = str(config.get("token") or "").strip()
        if not base_url or not token:
            return {"status": "error", "message": "未配置 Gotify 地址或 Token"}
        try:
            priority = int(config.get("priority") or 5)
        except (TypeError, ValueError):
            priority = 5
        try:
            with httpx.Client(timeout=12, follow_redirects=True) as client:
                resp = client.post(
                    f"{base_url}/message",
                    params={"token": token},
                    json={"title": title, "message": message, "priority": priority},
                )
                resp.raise_for_status()
                return {"status": "ok", "message": "Gotify 通知已发送"}
        except httpx.HTTPError as exc:
            return {"status": "error", "message": f"Gotify 发送失败: {exc}"}
    if channel_type == "wechat_work":
        if not wechat_work_configured(config):
            return {"status": "error", "message": "未配置企业微信 CorpID、Secret 或应用 ID"}
        try:
            return send_wechat_work_payload(
                config,
                wechat_work_message_payload(config, title, message, event_key=event_key, payload=payload or {}),
            )
        except Exception as exc:
            return {"status": "error", "message": f"企业微信发送失败: {exc}"}
    return {"status": "error", "message": "未知通知通道"}


def send_test_notification(channel: str, config: dict[str, Any]) -> dict[str, object]:
    channels = config.get("channels", []) if isinstance(config, dict) else []
    if isinstance(channels, list):
        channel_config = next(
            (
                item
                for item in channels
                if isinstance(item, dict) and str(item.get("id") or item.get("type") or "") == channel
            ),
            None,
        )
        if channel_config:
            return send_test_notification_channel(channel_config)
    if isinstance(channels, dict):
        legacy = channels.get(channel)
        if isinstance(legacy, dict):
            return send_test_notification_channel(
                {
                    "id": channel,
                    "type": channel,
                    "name": channel,
                    "enabled": legacy.get("enabled", True),
                    "config": {key: value for key, value in legacy.items() if key != "enabled"},
                }
            )
    return {"status": "error", "message": "未找到通知通道"}


def send_test_notification_channel(channel_config: dict[str, Any]) -> dict[str, object]:
    title = "MovieMuse 通知测试"
    message = "这是一条测试通知，用于确认通知通道可以正常发送。"
    result = send_notification_channel_message(channel_config, title, message)
    if result.get("status") == "ok":
        channel_type = str(channel_config.get("type") or "").strip().lower()
        label = "Gotify" if channel_type == "gotify" else "Server 酱" if channel_type == "serverchan" else "企业微信" if channel_type == "wechat_work" else "通知"
        return {"status": "ok", "message": f"{label} 测试通知已发送"}
    return result


def wechat_work_test_suite_samples() -> list[dict[str, Any]]:
    cover = "https://pics.dmm.co.jp/mono/movie/adult/ipzz828/ipzz828pl.jpg"
    sample_title = "IPZZ-828 露出水着で晒された水泳部顧問の肉感健康的ボディ"
    now_text = local_time_text()
    return [
        {
            "event_key": "av_subscribed",
            "payload": {
                "status": "subscribed",
                "title": sample_title,
                "detail": sample_title,
                "av_id": "IPZZ-828",
                "release_date": "2026-06-12",
                "cover": cover,
                "time": now_text,
            },
        },
        {
            "event_key": "subscription_in_library",
            "payload": {
                "status": "in_library",
                "title": sample_title,
                "detail": "IPZZ-828 已入库，可在 Jellyfin 播放",
                "av_id": "IPZZ-828",
                "path": "/media/downloads/IPZZ-828.mp4",
                "file_name": "IPZZ-828.mp4",
                "save_path": "/media/downloads",
                "cover": cover,
                "time": now_text,
            },
        },
        {
            "event_key": "wash_completed",
            "payload": {
                "status": "completed",
                "title": sample_title,
                "detail": "IPZZ-828 洗版完成，新版本已激活",
                "av_id": "IPZZ-828",
                "path": "/media/processed/IPZZ-828/IPZZ-828.chinese.mp4",
                "file_name": "IPZZ-828.chinese.mp4",
                "save_path": "/media/processed/IPZZ-828",
                "cover": cover,
                "time": now_text,
            },
        },
        {
            "event_key": "task_failed",
            "payload": {
                "status": "failed",
                "title": "任务失败告警",
                "detail": "测试失败通知：下载器连接异常。",
                "av_id": "IPZZ-999",
                "time": now_text,
            },
        },
        {
            "event_key": "scan_completed",
            "payload": {
                "status": "completed",
                "title": "重复视频扫描完成",
                "detail": "扫描 128 个媒体文件，发现重复组 2 个。",
                "time": now_text,
            },
        },
        {
            "event_key": "subtitle_completed",
            "payload": {
                "status": "completed",
                "title": "字幕任务完成",
                "detail": "IPZZ-828 字幕生成完成，已保存到媒体目录。",
                "av_id": "IPZZ-828",
                "path": "/media/downloads/IPZZ-828.srt",
                "time": now_text,
            },
        },
        {
            "event_key": "subtitle_failed",
            "payload": {
                "status": "failed",
                "title": "字幕任务失败",
                "detail": "IPZZ-828 字幕生成失败：测试错误消息。",
                "av_id": "IPZZ-828",
                "path": "/media/downloads/IPZZ-828.mp4",
                "time": now_text,
            },
        },
    ]


@dataclass
class NotificationDelivery:
    services: ControllerServices

    def send_notification_event(self, event_key: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        settings_data = self.services.system_settings().get()
        notifications = settings_data.get("notifications", {}) if isinstance(settings_data.get("notifications"), dict) else {}
        events = notifications.get("events") if isinstance(notifications.get("events"), dict) else {}
        supported_events = {str(item.get("key") or "") for item in NOTIFICATION_EVENTS}
        if event_key not in supported_events or not bool(events.get(event_key, False)):
            return {"status": "skipped", "reason": "event_disabled", "event": event_key}
        channels = [item for item in notifications.get("channels", []) if isinstance(item, dict) and item.get("enabled")]
        if not channels:
            return {"status": "skipped", "reason": "no_enabled_channels", "event": event_key}

        event_name = notification_event_name(event_key)
        payload = dict(data or {})
        payload.setdefault("event_name", event_name)
        payload.setdefault("title", event_name)
        payload.setdefault("status", "ok")
        payload.setdefault("detail", notification_detail(payload))
        payload.setdefault("time", local_time_text())
        payload["title"] = notification_safe_text(payload.get("title"), event_name)
        payload["detail"] = notification_safe_text(payload.get("detail"), notification_detail({**payload, "detail": ""}))
        if notification_recently_sent(event_key, payload):
            return {"status": "skipped", "reason": "deduped", "event": event_key}
        templates = notifications.get("templates") if isinstance(notifications.get("templates"), dict) else {}
        template = templates.get(event_key) if isinstance(templates.get(event_key), dict) else default_notification_template(event_key)
        if notification_template_looks_broken(template):
            template = default_notification_template(event_key)
        title = render_notification_template(str(template.get("title") or ""), payload)
        message = render_notification_template(str(template.get("message") or ""), payload)

        results: list[dict[str, Any]] = []
        for channel in channels:
            result = send_notification_channel_message(channel, title, message, event_key=event_key, payload=payload)
            results.append({"channel": channel.get("id") or channel.get("type"), **result})
        ok = any(item.get("status") == "ok" for item in results)
        self.services.log("info" if ok else "error", "notification", f"通知事件：{event_name}", {"event": event_key, "results": results, "payload": payload})
        return {"status": "ok" if ok else "error", "event": event_key, "results": results}

    def send_wechat_work_test_suite(self, channel_config: dict[str, Any]) -> dict[str, object]:
        channel_type = str(channel_config.get("type") or "").strip().lower()
        if channel_type != "wechat_work":
            return {"status": "error", "message": "请选择企业微信通知通道", "sent": 0, "total": 0, "results": []}
        results: list[dict[str, Any]] = []
        notifications = self.services.system_settings().get().get("notifications", {})
        templates = notifications.get("templates") if isinstance(notifications, dict) and isinstance(notifications.get("templates"), dict) else {}
        for sample in wechat_work_test_suite_samples():
            event_key = str(sample.get("event_key") or "")
            event_name = notification_event_name(event_key)
            payload = sample.get("payload") if isinstance(sample.get("payload"), dict) else {}
            payload = dict(payload)
            payload.setdefault("event_name", event_name)
            payload.setdefault("status", "ok")
            payload.setdefault("title", event_name)
            payload.setdefault("detail", notification_detail(payload))
            payload.setdefault("time", local_time_text())
            template = templates.get(event_key) if isinstance(templates.get(event_key), dict) else default_notification_template(event_key)
            if notification_template_looks_broken(template):
                template = default_notification_template(event_key)
            title = render_notification_template(str(template.get("title") or ""), payload)
            message = render_notification_template(str(template.get("message") or ""), payload)
            result = send_notification_channel_message(
                channel_config,
                title,
                message,
                event_key=event_key,
                payload=payload,
            )
            results.append({"event": event_key, **result})
        sent = sum(1 for item in results if item.get("status") == "ok")
        total = len(results)
        return {
            "status": "ok" if sent == total else "error",
            "message": f"企业微信测试通知已发送 {sent}/{total}",
            "sent": sent,
            "total": total,
            "results": results,
        }
