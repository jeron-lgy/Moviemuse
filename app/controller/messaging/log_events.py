"""Write application logs and translate selected workflow events into notifications."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ...shared.log_service import AppLogService


@dataclass
class LogEvents:
    logs: Callable[[], AppLogService]
    notify: Callable[..., Any]

    def app_log(self, level: str, source: str, message: str, data: dict[str, Any] | None = None) -> None:
        try:
            self.logs().write(level, source, message, data)
        except Exception as exc:
            print(f"[LogService] write failed: {exc}", flush=True)
        try:
            self.notify_from_app_log(level, source, message, data or {})
        except Exception as exc:
            print(f"[NotificationLogHook] failed: {exc}", flush=True)

    def notify_from_app_log(self, level: str, source: str, message: str, data: dict[str, Any]) -> None:
        if source == "notification":
            return
        sender = self.notify
        stage = str(data.get("stage") or "")
        av_id = str(data.get("av_id") or "")
        title = str(data.get("title") or data.get("mteam_torrent_title") or av_id or message)
        if stage == "mteam_search_empty":
            return
        if message in {"自动订阅新增番号", "女优一键订阅新增番号"} or stage == "actress_subscribe_latest_added":
            return
        if stage == "download_done":
            status = str(data.get("status") or "")
            event_key = "torrent_sent" if status in {"ok", "exists", "sent"} else "task_failed"
            sender(event_key, {
                "status": status or "done",
                "title": title,
                "detail": str(data.get("message") or message),
                "av_id": av_id,
                "torrent_id": data.get("torrent_id", ""),
                "torrent_title": data.get("torrent_title", ""),
                "site": data.get("site", ""),
                "size": data.get("size", ""),
                "seeders": data.get("seeders", ""),
                "downloader": data.get("downloader", ""),
                "cover": data.get("cover") or data.get("cover_url") or "",
            })
        elif stage in {"download_error", "download_qb_hash_conflict", "mteam_missing_id"}:
            sender("task_failed", {
                "status": str(data.get("status") or "failed"),
                "title": f"{message}：{av_id}" if av_id else message,
                "detail": str(data.get("error") or data.get("message") or message),
                "av_id": av_id,
                "torrent_id": data.get("torrent_id", ""),
            })
        elif level == "error" and source in {"subscription", "download", "mteam", "qbittorrent", "task", "wash", "postprocess"}:
            sender("task_failed", {
                "status": "failed",
                "title": message,
                "detail": str(data.get("error") or data.get("message") or message),
                "av_id": av_id,
                "task_id": data.get("task_id", ""),
            })
