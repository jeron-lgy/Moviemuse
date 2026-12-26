"""Dashboard task summaries and activity trends."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from ..shared.log_service import AppLogService
from ..shared.runtime import settings
from .postprocess_service import PostprocessService
from .scan_state import scan_cache
from .scanner import ScanResult
from .subscription_service import SubscriptionService
from .subscription_status import subscription_display_status
from .system_settings import SystemSettingsService


def dashboard_time(value: Any) -> str:
    try:
        ts = float(value or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts <= 0:
        return "暂无"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def dashboard_week_count(items: list[dict[str, Any]], key: str, start: float, end: float) -> int:
    total = 0
    for item in items:
        try:
            ts = float(item.get(key) or 0)
        except (TypeError, ValueError):
            ts = 0
        if start <= ts < end:
            total += 1
    return total


def dashboard_trend(current: int, previous: int) -> dict[str, str]:
    delta = current - previous
    if previous <= 0:
        if current > 0:
            return {"text": f"本周 +{current}", "tone": "up"}
        return {"text": "近 7 天持平", "tone": "flat"}
    percent = round(delta / previous * 100)
    if delta > 0:
        return {"text": f"较上周 +{percent}%", "tone": "up"}
    if delta < 0:
        return {"text": f"较上周 {percent}%", "tone": "down"}
    return {"text": "较上周持平", "tone": "flat"}


def task_label(task_id: str) -> str:
    labels = {
        "actress_poll": "女优订阅轮询",
        "av_download": "番号订阅下载",
        "wash_download": "洗版轮询",
        "postprocess_qb": "后处理下载检查",
        "maker_refresh": "厂牌发售更新",
        "ranking_refresh": "DMM/FANZA 榜单更新",
        "asset_maintenance": "资产缓存维护",
    }
    return labels.get(task_id, task_id or "自动任务")


def task_result_summary(result: dict[str, Any]) -> str:
    if not isinstance(result, dict):
        return ""
    parts: list[str] = []
    if "checked" in result:
        parts.append(f"检查 {result.get('checked')} 个")
    if "added" in result:
        added = result.get("added")
        parts.append(f"新增 {len(added) if isinstance(added, list) else added} 个")
    if "skipped" in result:
        skipped = result.get("skipped")
        parts.append(f"跳过 {len(skipped) if isinstance(skipped, list) else skipped} 个")
    if "errors" in result:
        errors = result.get("errors")
        parts.append(f"错误 {len(errors) if isinstance(errors, list) else errors} 个")
    if "processed" in result:
        parts.append(f"处理 {result.get('processed')} 个")
    if "refreshed" in result:
        refreshed = result.get("refreshed")
        parts.append(f"刷新 {len(refreshed) if isinstance(refreshed, list) else refreshed} 个")
    return " / ".join(parts) or str(result)[:80]


def build_dashboard_payload(
    service: SubscriptionService,
    system: SystemSettingsService,
    post: PostprocessService,
    log: AppLogService,
) -> dict[str, Any]:
    media_dirs, trash_dir, data_dir = settings()
    scan_cache.configure(data_dir)
    snapshot = scan_cache.snapshot()
    result = snapshot.result or ScanResult(tuple(), 0, 0, tuple(media_dirs), tuple(), tuple())
    avs = service.get_subscribed_av()
    actresses = service.get_subscribed_actresses()
    settings_data = service.get_settings()
    system_data = system.get()
    from .subscriptions.trial import public as trial_status
    qb_configured = bool(system_data.get("qbittorrent", {}).get("url") or trial_status())
    post_settings = post.get_settings()
    post_tasks = post.list_tasks(limit=200)
    logs = log.recent(120)

    now = time.time()
    week = 7 * 24 * 60 * 60
    current_week = (now - week, now)
    previous_week = (now - week * 2, now - week)
    av_week = dashboard_week_count(avs, "subscribed_at", *current_week)
    av_prev = dashboard_week_count(avs, "subscribed_at", *previous_week)
    actress_week = dashboard_week_count(actresses, "subscribed_at", *current_week)
    actress_prev = dashboard_week_count(actresses, "subscribed_at", *previous_week)
    error_week = dashboard_week_count([item for item in logs if item.get("level") == "error"], "ts", *current_week)
    error_prev = dashboard_week_count([item for item in logs if item.get("level") == "error"], "ts", *previous_week)

    pending = sum(1 for item in avs if subscription_display_status(item) == "subscribing")
    in_library = sum(1 for item in avs if subscription_display_status(item) == "in_library")
    washing = sum(1 for item in avs if subscription_display_status(item) == "washing")
    active_actresses = sum(1 for item in actresses if item.get("poll_enabled", True))
    duplicate_groups = len(result.groups)
    total_files = int(result.total_files or len(result.files))
    duplicate_files = int(result.duplicate_files or 0)
    duplicate_ratio = round(duplicate_files / total_files * 100) if total_files else 0
    scan_progress = round(snapshot.progress * 100)
    mteam_downloaded = sum(1 for item in avs if item.get("mteam_torrent_id") or item.get("download_status") in {"ok", "sent", "exists"})

    integrations = [
        {
            "name": "Jellyfin",
            "status": "已配置" if system_data.get("jellyfin", {}).get("url") else "未配置",
            "tone": "ok" if system_data.get("jellyfin", {}).get("url") else "muted",
        },
        {
            "name": "qBittorrent",
            "status": "已配置" if qb_configured else "未配置",
            "tone": "ok" if qb_configured else "muted",
        },
        {
            "name": "MTeam",
            "status": "已启用" if system_data.get("mteam", {}).get("enabled") else "未启用",
            "tone": "ok" if system_data.get("mteam", {}).get("enabled") else "muted",
        },
        {
            "name": "通知",
            "status": f"{len(system_data.get('notifications', {}).get('channels') or [])} 个通道",
            "tone": "ok" if system_data.get("notifications", {}).get("channels") else "muted",
        },
    ]

    queue_running_statuses = {
        "downloading",
        "sent_to_worker",
        "transcoding",
        "worker_done",
        "transcode_validating",
        "subtitle_processing",
        "subtitle_validating",
        "transcode_done",
    }
    queue_waiting_statuses = {"created", "torrent_pushed", "waiting_worker", "ready_to_run"}
    queue_failed_statuses = {"failed", "ignored", "conflict", "expired"}
    queue = {
        "running": sum(1 for task in post_tasks if str(task.get("status") or "") in queue_running_statuses),
        "waiting": sum(1 for task in post_tasks if str(task.get("status") or "") in queue_waiting_statuses),
        "completed": sum(1 for task in post_tasks if str(task.get("status") or "") == "completed"),
        "failed": sum(1 for task in post_tasks if str(task.get("status") or "") in queue_failed_statuses),
        "total": len(post_tasks),
    }

    recent_tasks: list[dict[str, Any]] = []
    for task in post_tasks[:10]:
        status = str(task.get("status") or "")
        stage = "生成字幕" if status in {"subtitle_processing", "subtitle_validating", "transcode_done"} else "转码" if status in {"sent_to_worker", "transcoding", "worker_done", "transcode_validating"} else "后处理"
        recent_tasks.append(
            {
                "type": stage,
                "title": str(task.get("av_id") or task.get("task_type") or "后处理任务"),
                "status": status or "created",
                "time": dashboard_time(task.get("updated_at") or task.get("created_at")),
                "ts": float(task.get("updated_at") or task.get("created_at") or 0),
                "note": str(task.get("error_message") or task.get("output_path") or task.get("input_path") or "")[:80],
            }
        )
    recent_avs = sorted(avs, key=lambda item: float(item.get("subscribed_at") or 0), reverse=True)[:8]
    for item in recent_avs:
        recent_tasks.append(
            {
                "type": "订阅",
                "title": str(item.get("id") or item.get("av_id") or "番号订阅"),
                "status": str(item.get("status") or "pending"),
                "time": dashboard_time(item.get("subscribed_at")),
                "ts": float(item.get("subscribed_at") or 0),
                "note": str(item.get("title") or "")[:80],
            }
        )
    last_task_results = settings_data.get("last_task_results") if isinstance(settings_data.get("last_task_results"), dict) else {}
    for item in last_task_results.values():
        if not isinstance(item, dict):
            continue
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        recent_tasks.append(
            {
                "type": "自动任务",
                "title": task_label(str(item.get("task_id") or "")),
                "status": str(item.get("status") or "ok"),
                "time": dashboard_time(item.get("ran_at")),
                "ts": float(item.get("ran_at") or 0),
                "note": task_result_summary(result),
            }
        )
    recent_tasks = sorted(recent_tasks, key=lambda item: float(item.get("ts") or 0), reverse=True)[:8]

    return {
        "cards": [
            {"label": "订阅番号", "value": len(avs), "note": f"{pending} 个订阅中 / {in_library} 个已入库", "trend": dashboard_trend(av_week, av_prev)},
            {"label": "订阅女优", "value": len(actresses), "note": f"{active_actresses} 个正在轮询", "trend": dashboard_trend(actress_week, actress_prev)},
            {"label": "媒体扫描", "value": total_files, "note": f"{duplicate_groups} 组重复 / {duplicate_ratio}% 重复文件", "trend": {"text": "缓存快照", "tone": "flat"}},
            {"label": "异常事件", "value": error_week, "note": f"最近日志 {len(logs)} 条", "trend": dashboard_trend(error_week, error_prev)},
        ],
        "subscription": {
            "pending": pending,
            "in_library": in_library,
            "washing": washing,
            "downloaded": mteam_downloaded,
            "total": max(len(avs), 1),
        },
        "scan": {
            "status": snapshot.status,
            "progress": scan_progress,
            "started_at": dashboard_time(snapshot.started_at),
            "finished_at": dashboard_time(snapshot.finished_at),
            "current_path": snapshot.current_path or "",
            "scanned_dirs": [str(path) for path in (snapshot.scanned_dirs or tuple(media_dirs))],
        },
        "tasks": [
            {"name": "女优订阅轮询", "cron": settings_data.get("actress_cron", ""), "last": dashboard_time(settings_data.get("last_poll_at"))},
            {"name": "番号下载检查", "cron": settings_data.get("av_cron", ""), "last": dashboard_time(settings_data.get("last_av_poll_at"))},
            {"name": "厂牌更新", "cron": settings_data.get("maker_cron", ""), "last": dashboard_time(settings_data.get("last_maker_poll_at"))},
            {"name": "榜单更新", "cron": settings_data.get("ranking_cron", ""), "last": dashboard_time(settings_data.get("last_ranking_poll_at"))},
        ],
        "queue": queue,
        "integrations": integrations,
        "automation": {
            "auto_transcode_enabled": bool(post_settings.get("auto_transcode_enabled")),
            "auto_subtitle_enabled": bool(post_settings.get("auto_subtitle_enabled")),
            "worker_auto_run": bool(post_settings.get("worker_auto_run")),
            "target_codec": post_settings.get("target_codec") or "av1",
            "crf": post_settings.get("crf") or 36,
            "preset": post_settings.get("preset") or "p1",
        },
        "recent_tasks": recent_tasks,
        "logs": logs[:6],
    }
