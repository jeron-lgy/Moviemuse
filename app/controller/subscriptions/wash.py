"""Manage replacement requests, expiry and links to the previous media version."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ..catalog import canonical_av_id
from ..dependencies import ComputeGateway, ControllerServices
from ..postprocess_service import DEFAULT_POSTPROCESS_OUTPUT_DIR, automation_since, in_automation_window
from ..postprocessing.media import path_under
from ..postprocessing.repairs import is_repair_task, repair_in_progress
from ..worker_results import postprocess_task_is_terminal, request_task_stop
from .library import SubscriptionLibrary, task_owned_input_media_path


def wash_task_type(mode: str) -> str:
    return "wash_4k" if mode == "4k" else "wash_chinese"


def complete_wash_if_jellyfin_ready(av: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "ignored",
        "message": "旧 Jellyfin 库洗版替换流程已停用，洗版完成必须通过后处理版本链激活",
    }


def wash_filters_for_mode(mode: str, wash_settings: dict[str, Any]) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    if mode == "chinese":
        filters["only_chinese"] = True
    if mode == "4k":
        filters["only_uhd"] = True
    try:
        max_size_gb = int(wash_settings.get("max_size_gb") or 0)
    except (TypeError, ValueError):
        max_size_gb = 0
    if max_size_gb:
        filters["max_size_mb"] = max_size_gb * 1024
    return filters


def complete_wash_replacement(av_id: str, mode: str, *, new_item: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "status": "ignored",
        "message": "旧 Jellyfin 库洗版替换流程已停用，洗版替换必须绑定 media_versions 的 active version",
    }


def wash_mode_from_task_type(task_type: str) -> str:
    if task_type == "wash_4k":
        return "4k"
    if task_type == "wash_chinese":
        return "chinese"
    return ""


@dataclass(frozen=True)
class WashRequests:
    services: ControllerServices
    subscription_library: SubscriptionLibrary
    compute: ComputeGateway

    def stop_task(self, task: dict[str, Any], status: str, code: str, message: str) -> dict[str, Any]:
        return request_task_stop(self.services.postprocess(), self.compute, task,
                                 final_status=status, code=code, message=message)

    def expire_wash_requests_with_postprocess(self) -> int:
        service = self.services.subscriptions()
        post = self.services.postprocess()
        since = automation_since(post.get_settings())
        changed = service.expire_wash_requests(since=since)
        for item in service.get_subscribed_av():
            wash = item.get("wash") if isinstance(item.get("wash"), dict) else {}
            if wash.get("status") != "expired" or not in_automation_window(wash.get("requested_at"), since):
                continue
            task_id = str(wash.get("task_id") or "")
            if not task_id:
                continue
            task = post.get_task(task_id)
            if (task and in_automation_window(task.get("created_at"), since)
                    and not postprocess_task_is_terminal(task) and not repair_in_progress(task)):
                stopped = self.stop_task(task, "expired", "wash_expired", "洗版任务超过设置期限，已自动取消")
                if stopped["status"] == "cancel_pending":
                    continue
                post.add_event(task_id, "info", "wash_expired", "洗版任务超过设置期限，已自动取消", {"av_id": item.get("id", "")})
        return changed

    def ensure_wash_supersede_version(self, av: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        av_id = canonical_av_id(av.get("id"))
        active = self.subscription_library.active_media_version_for_av(av_id)
        if active and canonical_av_id(active.get("av_id")) == av_id:
            return active

        acquisition_task = self.subscription_library.related_postprocess_task_for_av(av_id, str(av.get("qb_hash") or ""))
        acquired_input_path = task_owned_input_media_path(acquisition_task)
        source_path = str(
            (active or {}).get("path")
            or av.get("jellyfin_path")
            or self.subscription_library.managed_output_file_for_av(av_id)
            or acquired_input_path
            or ""
        ).strip()
        if not source_path:
            raise HTTPException(status_code=409, detail="未定位到当前媒体文件，无法创建洗版任务")
        source = Path(source_path)
        output_root = Path(str(post.get_settings().get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
        if not source.is_file():
            raise HTTPException(status_code=409, detail="当前媒体文件不存在，无法创建洗版任务")
        task_owns_source = bool(
            acquired_input_path
            and source.resolve() == Path(acquired_input_path).resolve()
        )
        if not path_under(source, output_root) and not task_owns_source:
            raise HTTPException(status_code=409, detail="当前媒体文件不在 MovieMuse 托管输出目录，拒绝自动替换")
        if active and str(active.get("generated_by") or "") != "moviemuse":
            raise HTTPException(status_code=409, detail="当前媒体版本不是 MovieMuse 托管版本，拒绝自动替换")

        stat = source.stat()
        registered = post.add_version(
            av_id=av_id,
            path=str(source),
            source_type=str((active or {}).get("source_type") or (acquisition_task or {}).get("task_type") or "jellyfin"),
            codec=str((active or {}).get("codec") or ""),
            has_chinese_subtitle=bool((active or {}).get("has_chinese_subtitle")),
            status="active",
            generated_by="moviemuse",
            file_size=int((active or {}).get("file_size") or stat.st_size),
            file_hash=str((active or {}).get("file_hash") or ""),
            mtime=float((active or {}).get("mtime") or stat.st_mtime),
            metadata={
                "registered_from": "wash_request",
                "legacy_version_id": str((active or {}).get("id") or ""),
                "jellyfin_item_id": str(av.get("jellyfin_item_id") or ""),
                "acquisition_task_id": str((acquisition_task or {}).get("id") or ""),
            },
        )
        self.services.log("info", "postprocess", "洗版旧文件已登记到版本链", {
            "stage": "wash_supersede_registered",
            "av_id": av_id,
            "version_id": registered.get("id", ""),
            "path": str(source),
            "legacy_version_id": str((active or {}).get("id") or ""),
        })
        return registered

    def ensure_wash_postprocess_task(self, av: dict[str, Any], mode: str) -> dict[str, Any]:
        service = self.services.subscriptions()
        post = self.services.postprocess()
        av_id = str(av.get("id") or "")
        wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
        task_id = str(wash.get("task_id") or "")
        existing = post.get_task(task_id) if task_id else None
        if repair_in_progress(existing):
            existing = None
        if existing and existing["status"] == "cancel_pending":
            raise HTTPException(status_code=409, detail="旧洗版任务尚未确认停止，请稍后重试")
        if existing and str(existing.get("task_type") or "") != wash_task_type(mode):
            if not postprocess_task_is_terminal(existing):
                stopped = self.stop_task(existing, "ignored", "wash_mode_changed", "洗版目标已变更，旧任务停止跟踪")
                if stopped["status"] == "cancel_pending":
                    raise HTTPException(status_code=409, detail="旧洗版任务尚未确认停止，请稍后重试")
            existing = None
        if existing and existing.get("status") not in {"completed", "expired", "ignored"}:
            if existing.get("supersede_version_id") and existing.get("supersede_path"):
                return existing
            active = self.ensure_wash_supersede_version(av)
            updated = post.update_task(
                task_id,
                supersede_version_id=str(active.get("id") or ""),
                supersede_path=str(active.get("path") or ""),
            )
            service.update_av_wash(av_id, {
                "mode": mode,
                "status": str(wash.get("status") or "requested"),
                "task_id": task_id,
                "old_path": str(active.get("path") or ""),
            })
            return updated or existing
        active = self.ensure_wash_supersede_version(av)
        task = post.create_task(
            av_id=av_id,
            task_type=wash_task_type(mode),
            status="created",
            supersede_version_id=str(active.get("id") or "") if active else "",
            supersede_path=str(active.get("path") or "") if active else "",
            target_codec=str(post.get_settings().get("target_codec") or "av1"),
            needs_subtitle=bool(post.get_settings().get("auto_subtitle_enabled")),
            data={"wash_mode": mode, "title": av.get("title", "")},
        )
        service.update_av_wash(av_id, {
            "mode": mode,
            "status": str(wash.get("status") or "requested"),
            "task_id": task["id"],
            "old_path": str(active.get("path") or ""),
        })
        self.services.log("info", "postprocess", "洗版后处理任务已创建", {
            "stage": "postprocess_wash_task_created",
            "task_id": task["id"],
            "av_id": av_id,
            "mode": mode,
            "supersede_version_id": task.get("supersede_version_id", ""),
            "supersede_path": task.get("supersede_path", ""),
        })
        return task

    def create_subscription_postprocess_task(self, av: dict[str, Any]) -> dict[str, Any]:
        post = self.services.postprocess()
        settings_payload = post.get_settings()
        task, created = post.ensure_task(
            av_id=str(av.get("id") or ""),
            task_type="subscription",
            status="mteam_searching",
            target_codec=str(settings_payload.get("target_codec") or "av1"),
            needs_subtitle=bool(settings_payload.get("auto_subtitle_enabled")),
            data={"title": av.get("title", "")},
            reusable_error_codes={"download_push_failed", "mteam_missing_id", "mteam_not_found"},
        )
        self.services.log("info", "postprocess", "普通订阅后处理任务已准备", {
            "stage": "postprocess_subscription_task_created" if created else "postprocess_subscription_task_reused",
            "task_id": task["id"],
            "av_id": av.get("id", ""),
            "created": created,
        })
        if not created:
            post.add_event(str(task["id"]), "info", "task_reused", "复用番号现有后处理任务", {"av_id": av.get("id", "")})
        return task

    def sync_completed_wash_postprocess_tasks(self, limit: int = 200) -> dict[str, Any]:
        post = self.services.postprocess()
        service = self.services.subscriptions()
        subscriptions = {
            str(item.get("id") or ""): item
            for item in service.get_subscribed_av()
            if isinstance(item, dict)
        }
        checked = 0
        synced: list[dict[str, str]] = []
        for task in post.list_tasks(statuses=["completed"], limit=limit, automatic_only=True):
            if is_repair_task(task):
                continue
            mode = wash_mode_from_task_type(str(task.get("task_type") or ""))
            av_id = str(task.get("av_id") or "")
            if not mode or not av_id:
                continue
            checked += 1
            output_path = str(task.get("output_path") or "")
            wash = subscriptions.get(av_id, {}).get("wash")
            wash = wash if isinstance(wash, dict) else {}
            if wash.get("status") == "completed" and str(wash.get("new_path") or "") == output_path:
                continue
            updated = service.update_av_wash(av_id, {
                "mode": mode,
                "status": "completed",
                "download_status": "completed",
                "download_message": "洗版后处理完成",
                "new_path": output_path,
                "task_id": str(task.get("id") or ""),
                "qb_hash": str(task.get("torrent_hash") or ""),
            })
            if updated:
                post.add_event(str(task.get("id") or ""), "info", "wash_status_synced", "洗版订阅状态已同步为完成", {
                    "av_id": av_id,
                    "mode": mode,
                    "new_path": output_path,
                })
                synced.append({"task_id": str(task.get("id") or ""), "av_id": av_id, "mode": mode})
        return {"checked": checked, "synced": synced}

    def sync_wash_status_for_postprocess_task(self, task: dict[str, Any], status: str, message: str) -> dict[str, Any] | None:
        mode = wash_mode_from_task_type(str(task.get("task_type") or ""))
        av_id = str(task.get("av_id") or "")
        if not mode or not av_id:
            return None
        return self.services.subscriptions().update_av_wash(av_id, {
            "mode": mode,
            "status": status,
            "download_status": status,
            "download_message": message,
            "task_id": str(task.get("id") or ""),
            "qb_hash": str(task.get("torrent_hash") or ""),
        })
