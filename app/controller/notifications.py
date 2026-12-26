"""Notification templates, deduplication and message formatting."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any


notification_dedupe_lock = threading.RLock()
notification_dedupe: dict[str, float] = {}


NOTIFICATION_EVENTS: tuple[dict[str, str], ...] = (
    {"key": "av_subscribed", "name": "番号已加入订阅", "description": "手动或自动新增番号订阅后发送。"},
    {"key": "subscription_in_library", "name": "订阅已入库", "description": "订阅番号从未入库变为 Jellyfin 已确认可播放时发送一次。"},
    {"key": "wash_completed", "name": "洗版已完成", "description": "洗版的新媒体版本完成校验并激活后发送一次。"},
    {"key": "task_failed", "name": "任务失败告警", "description": "订阅轮询、下载、集成测试等链路失败时发送。"},
    {"key": "scan_completed", "name": "重复视频扫描完成", "description": "重复视频扫描结束后发送摘要。"},
    {"key": "subtitle_completed", "name": "字幕任务完成", "description": "字幕生成或翻译完成后发送。"},
    {"key": "subtitle_failed", "name": "字幕任务失败", "description": "字幕生成、翻译失败后发送。"},
)


def notification_event_name(event_key: str) -> str:
    event = next((item for item in NOTIFICATION_EVENTS if item.get("key") == event_key), None)
    return str((event or {}).get("name") or event_key)


def default_notification_template(event_key: str) -> dict[str, str]:
    event_name = notification_event_name(event_key)
    return {
        "title": f"MovieMuse：{event_name}",
        "message": "{event_name}\n状态：{status}\n详情：{detail}\n时间：{time}",
    }


def notification_template_looks_broken(template: dict[str, Any]) -> bool:
    text = f"{template.get('title') or ''}\n{template.get('message') or ''}"
    broken_markers = ("锛", "鐘", "歿", "亄", "閫", "绯", "�")
    return any(marker in text for marker in broken_markers)


def render_notification_template(template: str, data: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = data.get(key)
        if value is None:
            return match.group(0)
        return str(value)

    return re.sub(r"\{([a-zA-Z0-9_]+)\}", replace, str(template or ""))


def notification_detail(data: dict[str, Any]) -> str:
    detail = str(data.get("detail") or data.get("message") or "").strip()
    if detail and not notification_text_looks_broken(detail):
        return detail
    parts: list[str] = []
    for key in ("av_id", "title", "actress", "torrent_title", "task_id", "path"):
        value = str(data.get(key) or "").strip()
        if value:
            parts.append(f"{key}: {value}")
    return "；".join(parts) or "事件已处理"


def notification_text_looks_broken(value: object) -> bool:
    text = str(value or "")
    if text.count("?") >= 3:
        return True
    broken_markers = ("锛", "歿", "鐘", "閫", "绯荤", "娑堟", "浠诲", "灏侀")
    return any(marker in text for marker in broken_markers)


def notification_safe_text(value: object, fallback: str) -> str:
    text = str(value or "").strip()
    if not text or notification_text_looks_broken(text):
        return fallback
    return text


def notification_short_text(value: object, fallback: str = "-") -> str:
    text = notification_safe_text(value, fallback)
    text = re.sub(r"\s+", " ", text).strip()
    return text or fallback


def notification_filename(path: object, fallback: str = "-") -> str:
    text = str(path or "").strip()
    if not text:
        return fallback
    return Path(text.replace("\\", "/")).name or fallback


def notification_parent_path(path: object, fallback: str = "-") -> str:
    text = str(path or "").strip()
    if not text:
        return fallback
    normalized = text.replace("\\", "/")
    parent = str(Path(normalized).parent).replace("\\", "/")
    return parent if parent and parent != "." else fallback


def notification_dedupe_key(event_key: str, data: dict[str, Any]) -> str:
    identity = (
        data.get("av_id")
        or data.get("torrent_id")
        or data.get("task_id")
        or data.get("path")
        or data.get("detail")
        or data.get("title")
        or ""
    )
    return f"{event_key}:{str(identity)[:180]}:{data.get('status') or ''}"


def notification_recently_sent(event_key: str, data: dict[str, Any], window_seconds: int = 90) -> bool:
    key = notification_dedupe_key(event_key, data)
    now = time.time()
    with notification_dedupe_lock:
        expired = [item for item, ts in notification_dedupe.items() if now - ts > window_seconds]
        for item in expired:
            notification_dedupe.pop(item, None)
        previous = notification_dedupe.get(key)
        if previous and now - previous <= window_seconds:
            return True
        notification_dedupe[key] = now
    return False


def wechat_notification_cover_url(config: dict[str, Any], payload: dict[str, Any]) -> str:
    for key in ("cover", "cover_url", "cover_proxy", "latest_cover", "image", "poster", "picurl"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return str(config.get("default_image_url") or "").strip()


def wechat_notification_article_url(config: dict[str, Any], payload: dict[str, Any], image_url: str = "") -> str:
    for value in (
        config.get("article_url"),
        payload.get("article_url"),
        payload.get("url"),
        payload.get("page_url"),
        payload.get("detail_url"),
        payload.get("dmm_url"),
        payload.get("javdb_url"),
        image_url,
    ):
        text = str(value or "").strip()
        if text.startswith(("http://", "https://")):
            return text
    return "https://work.weixin.qq.com"


def wechat_force_news_event(event_key: str) -> bool:
    return event_key in {"av_subscribed", "subscription_in_library", "wash_completed"}


def wechat_text_only_event(event_key: str) -> bool:
    return event_key in {"automation_actress_poll", "automation_av_download", "automation_wash_download"}


def wechat_notification_text(event_key: str, title: str, message: str, payload: dict[str, Any]) -> tuple[str, str, str]:
    av_id = notification_short_text(payload.get("av_id") or payload.get("id"), "")
    item_title = notification_short_text(payload.get("title") or title, av_id or "MovieMuse")
    if event_key == "av_subscribed":
        heading = f"番号{av_id}已加入订阅" if av_id else "番号已加入订阅"
        release_date = notification_short_text(payload.get("release_date") or payload.get("date"), "")
        body_lines = [item_title if item_title and item_title != av_id else notification_short_text(payload.get("detail") or message, "")]
        if release_date:
            body_lines.append(f"发售日期：{release_date}")
        body = "\n".join(line for line in body_lines if line)
        content = f"{heading}\n\n{body}".strip()
        return heading, body, content
    if event_key == "torrent_sent":
        heading = f"番号{av_id}开始下载" if av_id else "番号开始下载"
        site = notification_short_text(payload.get("site") or payload.get("source") or "馒头")
        size = notification_short_text(payload.get("size") or payload.get("size_text") or payload.get("torrent_size"), "-")
        seeders = notification_short_text(payload.get("seeders") or payload.get("seed_count") or payload.get("seeds"), "-")
        downloader = notification_short_text(payload.get("downloader") or "qbittorrent")
        body = "\n".join([
            f"站点：{site}",
            f"标题：{item_title}",
            f"大小：{size}",
            f"做种：{seeders}",
            f"下载器：{downloader}",
        ])
        return heading, body, f"{heading}\n\n{body}"
    if event_key in {"subscription_in_library", "wash_completed"}:
        action = "洗版完成" if event_key == "wash_completed" else "已入库"
        heading = f"番号{av_id}{action}" if av_id else action
        path = payload.get("path") or payload.get("output_path") or payload.get("jellyfin_path") or ""
        file_name = notification_short_text(payload.get("file_name") or notification_filename(path, ""), "-")
        save_path = notification_short_text(payload.get("save_path") or notification_parent_path(path, ""), "-")
        body = "\n".join([
            f"文件名称：{file_name}",
            f"保存路径：{save_path}",
        ])
        return heading, body, f"{heading}\n\n{body}"
    fallback = str(message or title or "").strip()
    return title, message, fallback


def wechat_work_message_payload(
    config: dict[str, Any],
    title: str,
    message: str,
    *,
    event_key: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    agent_id = int(str(config.get("agent_id") or "0") or 0)
    touser = str(config.get("touser") or "@all").strip() or "@all"
    payload = payload if isinstance(payload, dict) else {}
    wechat_title, wechat_description, content = wechat_notification_text(event_key, title, message, payload)
    image_url = wechat_notification_cover_url(config, payload)
    force_news = wechat_force_news_event(event_key)
    text_only = wechat_text_only_event(event_key)
    cover_enabled = bool(config.get("cover_enabled", False))
    if not text_only and (force_news or (cover_enabled and image_url)):
        article = {
            "title": wechat_title[:128],
            "description": wechat_description[:512],
            "url": wechat_notification_article_url(config, payload, image_url),
        }
        if cover_enabled and image_url:
            article["picurl"] = image_url
        return {
            "touser": touser,
            "msgtype": "news",
            "agentid": agent_id,
            "news": {"articles": [article]},
            "safe": 0,
            "enable_id_trans": 0,
            "enable_duplicate_check": 0,
        }
    return {
        "touser": touser,
        "msgtype": "text",
        "agentid": agent_id,
        "text": {"content": content[:2048]},
        "safe": 0,
        "enable_id_trans": 0,
        "enable_duplicate_check": 0,
    }
