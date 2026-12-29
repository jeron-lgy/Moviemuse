"""Schedule recurring controller jobs and record outcomes and notifications."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import HTTPException

from ...shared.runtime import local_now, local_time_text
from ..dashboard import task_label
from ..database_backups import backup_if_due
from . import resident
from ..dependencies import ControllerServices
from ..postprocessing.recovery import TaskRecovery
from .polling import SubscriptionPolling


AUTOMATION_NOTIFICATION_EVENTS: dict[str, str] = {
    "actress_poll": "automation_actress_poll",
    "av_download": "automation_av_download",
    "wash_download": "automation_wash_download",
}

CACHE_TASKS = frozenset({"maker_refresh", "ranking_refresh", "asset_maintenance"})
CATALOG_TASKS = CACHE_TASKS | {"actress_poll"}


def scheduled(task_id: str, settings: dict[str, Any]) -> bool:
    if os.getenv("MOVIEMUSE_ACCEPTANCE") == "1" or os.getenv("MOVIEMUSE_SAFE_MODE") == "1":
        return False
    if resident.production():
        # The legacy master switch must stay off. Only catalog jobs may run here.
        return task_id in CATALOG_TASKS and settings.get(task_id + "_enabled", task_id in CACHE_TASKS) is True
    return settings.get("poll_enabled", True) is True


def refresh_status(task_id: str, result: dict[str, Any]) -> str:
    if task_id not in {"maker_refresh", "ranking_refresh"}:
        return "ok"
    if result.get("errors"):
        return "partial" if result.get("refreshed") else "failed"
    return "partial" if result.get("partial_count") else "ok"


def automation_result_status(result: dict[str, Any]) -> str:
    errors = result.get("errors")
    if isinstance(errors, list) and errors:
        return "completed_with_errors"
    try:
        if int(errors or 0) > 0:
            return "completed_with_errors"
    except (TypeError, ValueError):
        pass
    return "completed"


def automation_task_notification_detail(task_id: str, result: dict[str, Any]) -> str:
    checked = int(result.get("checked") or 0)
    run_time = local_time_text("%H:%M:%S")
    if task_id == "actress_poll":
        added = len(result.get("added") or [])
        errors = result.get("errors") or []
        error_count = len(errors) if isinstance(errors, list) else int(errors or 0)
        return f"检查女优：{checked} 个\n新增番号：{added} 个\n错误：{error_count} 个\n执行时间：{run_time}"
    if task_id == "av_download":
        results = result.get("results") if isinstance(result.get("results"), list) else []
        not_found = sum(1 for item in results if isinstance(item, dict) and item.get("status") == "not_found")
        errors = sum(1 for item in results if isinstance(item, dict) and item.get("status") in {"error", "failed", "conflict"})
        return f"检查订阅番号：{checked} 个\n推送下载：{int(result.get('sent') or 0)} 个\n未找到资源：{not_found} 个\n错误：{errors} 个\n执行时间：{run_time}"
    if task_id == "wash_download":
        return (
            f"检查洗版番号：{checked} 个\n"
            f"推送下载：{int(result.get('sent') or 0)} 个\n"
            f"未匹配：{int(result.get('not_found') or 0)} 个\n"
            f"过期：{int(result.get('expired') or 0)} 个\n"
            f"错误：{int(result.get('errors') or 0)} 个\n"
            f"执行时间：{run_time}"
        )
    return f"任务已完成\n执行时间：{run_time}"


@dataclass(frozen=True)
class SubscriptionSchedule:
    services: ControllerServices
    maintain_asset_cache: Callable[..., dict[str, Any]]
    refresh_dmm_rankings: Callable[[], dict[str, Any]]
    refresh_pinned_makers: Callable[[], dict[str, Any]]
    subscription_poll_stop: threading.Event
    subscription_polling: SubscriptionPolling
    task_recovery: TaskRecovery
    _running: set[str] = field(default_factory=set, init=False, compare=False)
    _mutex: threading.Lock = field(default_factory=threading.Lock, init=False, compare=False)

    def subscription_tasks_payload(self) -> list[dict[str, Any]]:
        sub_settings = self.services.subscriptions().get_settings()
        last_results = sub_settings.get("last_task_results") if isinstance(sub_settings.get("last_task_results"), dict) else {}
        rows = [
            {
                "id": "actress_poll",
                "name": "女优订阅轮询",
                "cron": sub_settings.get("actress_cron") or "0 21 * * *",
                "last_run_at": sub_settings.get("last_poll_at") or 0,
                "last_result": last_results.get("actress_poll") or {},
                "description": "检查已订阅女优在限制日期之后的新番号。",
            },
            {
                "id": "av_download",
                "name": "番号订阅下载",
                "cron": sub_settings.get("av_cron") or "0 22 * * *",
                "last_run_at": sub_settings.get("last_av_poll_at") or 0,
                "last_result": last_results.get("av_download") or {},
                "description": "为订阅中的番号检查 Jellyfin、搜索 MTeam 并推送 qBittorrent。",
            },
            {
                "id": "wash_download",
                "name": "洗版轮询",
                "cron": sub_settings.get("wash_cron") or "0 22 * * *",
                "last_run_at": sub_settings.get("last_wash_poll_at") or 0,
                "last_result": last_results.get("wash_download") or {},
                "description": "为等待中的洗版番号搜索中文或 4K 资源并推送 qBittorrent。",
            },
            {
                "id": "postprocess_qb",
                "name": "后处理下载检查",
                "cron": sub_settings.get("postprocess_cron") or "*/5 * * * *",
                "last_run_at": sub_settings.get("last_postprocess_poll_at") or 0,
                "last_result": last_results.get("postprocess_qb") or {},
                "description": "轮询系统绑定的 qB 种子，确认下载完成并进入转码/字幕队列。",
            },
            {
                "id": "maker_refresh",
                "name": "厂牌发售更新",
                "cron": sub_settings.get("maker_cron") or "0 */6 * * *",
                "last_run_at": sub_settings.get("last_maker_poll_at") or 0,
                "last_result": last_results.get("maker_refresh") or {},
                "description": "刷新订阅设置中常驻厂牌的最近发售缓存。",
            },
            {
                "id": "ranking_refresh",
                "name": "DMM/FANZA 榜单更新",
                "cron": sub_settings.get("ranking_cron") or "30 4 */2 * *",
                "last_run_at": sub_settings.get("last_ranking_poll_at") or 0,
                "last_result": last_results.get("ranking_refresh") or {},
                "description": "每 2 天低频刷新作品周榜、作品月榜和女优榜，只缓存榜单信息和封面 URL。",
            },
            {
                "id": "asset_maintenance",
                "name": "资产缓存维护",
                "cron": sub_settings.get("asset_cron") or "15 3 * * *",
                "last_run_at": sub_settings.get("last_asset_poll_at") or 0,
                "last_result": last_results.get("asset_maintenance") or {},
                "description": "冻结已发售番号封面，清理缺失记录，并按容量回收非冻结资产。",
            },
        ]
        if resident.production():
            rows = [r for r in rows if r["id"] in CATALOG_TASKS]
        now = local_now()
        for row in rows:
            key = row["id"]
            last = row["last_result"]
            if last.get("status") == "ok":
                # Older controllers recorded "ok" even if every provider failed.
                last = row["last_result"] = dict(last, status=refresh_status(key, last.get("result") or {}))
            row.update(enabled=scheduled(key, sub_settings), running=key in self._running,
                       success_at=last.get("success_at", last.get("ran_at", 0)
                           if last.get("status") == "ok" and not (last.get("result") or {}).get("errors") else 0))
            upcoming = self.next_run(row["cron"], now) if row["enabled"] else None
            row.update(next_run_at=upcoming.timestamp() if upcoming else None, timezone=str(now.tzinfo or ""))
            if resident.production() and not (os.getenv("MOVIEMUSE_ACCEPTANCE") == "1"
                                              or os.getenv("MOVIEMUSE_SAFE_MODE") == "1"):
                row["switch"] = key + "_enabled"
        return rows

    def notify_automation_task_completed(self, task_id: str, result: dict[str, Any]) -> None:
        event_key = AUTOMATION_NOTIFICATION_EVENTS.get(task_id)
        if not event_key:
            return
        label = task_label(task_id)
        self.services.notify(event_key, {
            "status": automation_result_status(result),
            "title": f"{label}完成",
            "detail": automation_task_notification_detail(task_id, result),
            "task": task_id,
            "task_name": label,
            "checked": result.get("checked", 0),
            "sent": result.get("sent", 0),
            "added": len(result.get("added") or []),
            "errors": len(result.get("errors") or []) if isinstance(result.get("errors"), list) else int(result.get("errors") or 0),
        })

    def run_subscription_task(self, task_id: str, *, minute_key: str | None = None) -> dict[str, Any]:
        with self._mutex:
            if task_id in self._running:
                raise HTTPException(409, "任务正在执行，请稍后查看结果")
            self._running.add(task_id)
        try:
            return self._execute(task_id, minute_key)
        finally:
            with self._mutex:
                self._running.discard(task_id)

    def _execute(self, task_id, minute_key):
        if resident.production() and task_id in {"av_download", "wash_download", "postprocess_qb"}:
            raise HTTPException(409, "标准库统一跟踪下载和派发，请在订阅页管理自动订阅")
        service = self.services.subscriptions()
        self.services.log("info", "task", "开始执行定时任务", {"stage": "task_start", "task_id": task_id})
        try:
            if task_id == "actress_poll":
                result = self.subscription_polling.poll_subscriptions_once()
            elif task_id == "av_download":
                result = self.subscription_polling.download_pending_subscriptions()
            elif task_id == "wash_download":
                result = self.subscription_polling.download_pending_wash_subscriptions()
            elif task_id == "postprocess_qb":
                result = self.task_recovery.poll_postprocess_once()
            elif task_id == "maker_refresh":
                result = self.refresh_pinned_makers()
            elif task_id == "ranking_refresh":
                result = self.refresh_dmm_rankings()
            elif task_id == "asset_maintenance":
                result = self.maintain_asset_cache()
            else:
                raise HTTPException(status_code=404, detail="未知订阅任务")
        except Exception as exc:
            failure_result = {
                "status": "failed",
                "task_id": task_id,
                "error": str(exc),
                "failed_at": "task",
            }
            service.mark_task_poll(task_id, minute_key, failure_result, status="failed")
            self.services.notify("task_failed", {
                "status": "failed",
                "title": "定时任务执行失败",
                "detail": f"{task_id}: {exc}",
                "task_id": task_id,
            })
            raise
        service.mark_task_poll(task_id, minute_key, result, status=refresh_status(task_id, result))
        self.notify_automation_task_completed(task_id, result)
        self.services.log("info", "task", "定时任务执行完成", {"stage": "task_done", "task_id": task_id})
        return result

    def catalog_poll_loop(self) -> None:
        """Keep catalog and download jobs serial while the Worker poller stays responsive."""
        schedules = (
            ("actress_poll", "actress_cron", "last_poll_minute"),
            ("av_download", "av_cron", "last_av_poll_minute"),
            ("wash_download", "wash_cron", "last_wash_poll_minute"),
            ("maker_refresh", "maker_cron", "last_maker_poll_minute"),
            ("ranking_refresh", "ranking_cron", "last_ranking_poll_minute"),
            ("asset_maintenance", "asset_cron", "last_asset_poll_minute"),
        )
        if resident.production():
            schedules = tuple(row for row in schedules if row[0] not in {"av_download", "wash_download"})
        previous = {}
        while not self.subscription_poll_stop.is_set():
            try:
                service = self.services.subscriptions()
                settings = service.get_settings()
                now = local_now().replace(second=0, microsecond=0)
                for task_id, cron_key, last_key in schedules:
                    cron = settings.get(cron_key) or ""
                    enabled = scheduled(task_id, settings)
                    prior = previous.get(task_id)
                    previous[task_id] = (cron, enabled, now)
                    if not enabled:
                        continue
                    due = now if self.cron_matches(cron, now) else None
                    last_at = settings.get(last_key.replace("_minute", "_at")) or 0
                    if not due and resident.production() and task_id in CACHE_TASKS:
                        # Catch up only one cache window. Never replay subscriptions or downloads.
                        since = prior[2] if prior and prior[:2] == (cron, True) else now
                        if not prior and last_at:
                            since = datetime.fromtimestamp(last_at, now.tzinfo)
                        minute = now - timedelta(minutes=1)
                        while minute > since and minute >= now - timedelta(days=3):
                            if self.cron_matches(cron, minute):
                                due = minute
                                break
                            minute -= timedelta(minutes=1)
                    if not due or (task_id in CACHE_TASKS and last_at >= due.timestamp()):
                        continue
                    minute_key = due.strftime("%Y-%m-%d %H:%M")
                    current = service.get_settings()
                    if self.subscription_poll_stop.is_set():
                        break
                    if (not scheduled(task_id, current) or current.get(cron_key) != cron
                            or current.get(last_key) == minute_key
                            or (task_id in CACHE_TASKS and (current.get(last_key.replace("_minute", "_at")) or 0)
                                >= due.timestamp())):
                        continue
                    try:
                        self.run_subscription_task(task_id, minute_key=minute_key)
                    except Exception as exc:
                        print(f"[CatalogPoll] {task_id}: {exc}", flush=True)
            except Exception as exc:
                print(f"[CatalogPoll] error: {exc}", flush=True)
            self.subscription_poll_stop.wait(30)

    def subscription_poll_loop(self) -> None:
        """Own startup recovery, periodic snapshots, qB polling and Worker reconciliation."""
        startup_pending = True
        check_worker = False
        last_qb_check: tuple[str, datetime] | None = None
        while not self.subscription_poll_stop.is_set():
            try:
                service = self.services.subscriptions()
                # Both services initialize tables in the same database, even when polling is paused.
                post = self.services.postprocess()
                backup_if_due(post.db_file)
                sub_settings = service.get_settings()
                polling = sub_settings.get("poll_enabled", True)
                if startup_pending and (polling or post.get_settings().get("worker_auto_run", False)):
                    startup_pending = False
                    check_worker = False
                    try:
                        self.task_recovery.recover_on_startup()
                    except Exception as exc:
                        self.services.log("error", "postprocess", "启动恢复未完成，将继续定时轮询", {
                            "stage": "postprocess_startup_recovery", "error": str(exc),
                        })
                if not polling:
                    last_qb_check = None
                else:
                    now = local_now()
                    cron = str(sub_settings.get("postprocess_cron") or "")
                    due = now if self.cron_matches(cron, now) else None
                    if not due and last_qb_check and last_qb_check[0] == cron:
                        due = self._missed_qb_poll(cron, last_qb_check[1], now)
                    last_qb_check = (cron, now)
                    ran_postprocess = False
                    if due:
                        minute_key = due.strftime("%Y-%m-%d %H:%M")
                        previous = str(sub_settings.get("last_postprocess_poll_minute") or "")
                        if previous != minute_key and (due == now or previous < minute_key):
                            self.run_subscription_task("postprocess_qb", minute_key=minute_key)
                            ran_postprocess = True
                    if check_worker and not ran_postprocess:
                        self.task_recovery.maintain_worker()
            except Exception as exc:
                print(f"[SubscriptionPoll] error: {exc}", flush=True)
            check_worker = True
            self.subscription_poll_stop.wait(30)

    def _missed_qb_poll(self, cron: str, previous: datetime, now: datetime) -> datetime | None:
        # Large video checks can occupy the poll thread for several minutes. One
        # fresh qB snapshot covers all missed ticks. Never replay downloads or scans.
        if previous.utcoffset() != now.utcoffset():
            return None
        minute = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        # Bound the search in case the host clock jumps or the machine sleeps.
        for _ in range(60):
            if minute <= previous:
                break
            if self.cron_matches(cron, minute):
                return minute
            minute -= timedelta(minutes=1)
        return None

    def next_run(self, expression: str, now: datetime) -> datetime | None:
        """Return the next scheduled minute in the controller's clock, without replaying missed runs."""
        parts = expression.split()
        if len(parts) != 5:
            return None
        minute, hour, day, month, weekday = parts
        minutes = [m for m in range(60) if self.cron_part_matches(minute, m)]
        hours = [h for h in range(24) if self.cron_part_matches(hour, h)]
        if not minutes or not hours:
            return None
        start = now.replace(second=0, microsecond=0)
        deadline = start + timedelta(days=366)
        for offset in range(367):
            date = start + timedelta(days=offset)
            if not (self.cron_part_matches(day, date.day) and self.cron_part_matches(month, date.month)
                    and self.cron_part_matches(weekday, date.weekday())):
                continue
            for h in hours:
                if not offset and h < start.hour:
                    continue
                for m in minutes:
                    candidate = date.replace(hour=h, minute=m)
                    if candidate <= start or candidate > deadline:
                        continue
                    # A clock change may skip a local minute entirely.
                    if datetime.fromtimestamp(candidate.timestamp(), now.tzinfo) == candidate:
                        return candidate
        return None

    def cron_matches(self, expression: str, moment: datetime) -> bool:
        parts = expression.split()
        if len(parts) != 5:
            return False
        minute, hour, day, month, weekday = parts
        return (
            self.cron_part_matches(minute, moment.minute)
            and self.cron_part_matches(hour, moment.hour)
            and self.cron_part_matches(day, moment.day)
            and self.cron_part_matches(month, moment.month)
            and self.cron_part_matches(weekday, moment.weekday())
        )

    def cron_part_matches(self, part: str, value: int) -> bool:
        if part == "*":
            return True
        if "," in part:
            return any(self.cron_part_matches(item.strip(), value) for item in part.split(","))
        if part.startswith("*/"):
            try:
                step = int(part[2:])
                return step > 0 and value % step == 0
            except ValueError:
                return False
        try:
            return int(part) == value
        except ValueError:
            return False
