"""Reconcile subscription records with active media, local files and Jellyfin."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..catalog import canonical_av_id
from ..dependencies import ControllerServices
from ..media_paths import VIDEO_EXTENSIONS
from ..notifications import notification_filename, notification_parent_path
from ..postprocess_service import DEFAULT_POSTPROCESS_OUTPUT_DIR, TERMINAL_TASK_STATUSES, queue_resume_time
from ..postprocessing.repairs import is_repair_task
from ..scanner import detect_catalog_number
from ..subscription_status import subscription_is_in_library


def inferred_record_av_id(record: dict[str, Any]) -> str:
    direct_value = record.get("av_id") if "av_id" in record else record.get("id")
    direct = canonical_av_id(direct_value)
    if direct:
        return direct
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    candidates = [
        record.get("path"),
        record.get("input_path"),
        record.get("output_path"),
        record.get("content_path"),
        data.get("mteam_keyword"),
        data.get("selected_torrent_title"),
        data.get("qb_name"),
        data.get("title"),
    ]
    for candidate in candidates:
        detected = detect_catalog_number(str(candidate or ""))
        if detected:
            return canonical_av_id(detected)
    return ""


def record_matches_av_id(record: dict[str, Any], av_id: str) -> bool:
    target = canonical_av_id(av_id)
    if not target:
        return False
    if inferred_record_av_id(record) == target:
        return True
    compact_target = re.sub(r"[^A-Z0-9]", "", target)
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    candidates = [
        record.get("path"),
        record.get("input_path"),
        record.get("output_path"),
        record.get("content_path"),
        data.get("mteam_keyword"),
        data.get("selected_torrent_title"),
        data.get("qb_name"),
    ]
    for candidate in candidates:
        compact_candidate = re.sub(r"[^A-Z0-9]", "", str(candidate or "").upper())
        if compact_target and compact_target in compact_candidate:
            return True
    return False


SUBSCRIPTION_MEDIA_AVAILABLE_TASK_STATUSES = {
    "waiting_worker",
    "ready_to_run",
    "dispatching",
    "sent_to_worker",
    "transcoding",
    "worker_done",
    "transcode_validating",
    "transcode_done",
    "subtitle_processing",
    "subtitle_validating",
    "jellyfin_refreshing",
}


def task_owned_input_media_path(task: dict[str, Any] | None) -> str:
    if not task or str(task.get("task_type") or "") not in {"subscription", "external_qb"}:
        return ""
    input_path = str(task.get("input_path") or "").strip()
    if not input_path or not record_matches_av_id(task, str(task.get("av_id") or "")):
        return ""
    return input_path if Path(input_path).is_file() else ""


def subscription_task_media_path(task: dict[str, Any] | None) -> str:
    if str((task or {}).get("status") or "") not in SUBSCRIPTION_MEDIA_AVAILABLE_TASK_STATUSES:
        return ""
    return task_owned_input_media_path(task)


SUBSCRIPTION_TASK_DOWNLOAD_STATES = {
    "mteam_searching": ("searching", "正在搜索 MTeam 资源"),
    "torrent_pushed": ("downloading", "已推送 qBittorrent，等待下载"),
    "downloading": ("downloading", "qBittorrent 正在下载"),
    "waiting_worker": ("waiting_worker", "下载完成，等待算力端"),
    "waiting_input": ("downloaded", "qBittorrent 已完成，等待确认输入文件"),
    "ready_to_run": ("downloaded", "下载完成，等待后处理"),
    "dispatching": ("processing", "正在派发后处理任务"),
    "sent_to_worker": ("processing", "算力端正在处理"),
    "transcoding": ("processing", "正在转码"),
    "worker_done": ("processing", "算力端处理完成，正在校验"),
    "transcode_validating": ("processing", "正在校验转码结果"),
    "transcode_done": ("processing", "转码完成，正在处理字幕"),
    "subtitle_processing": ("processing", "正在生成字幕"),
    "subtitle_validating": ("processing", "正在校验字幕"),
    "jellyfin_refreshing": ("processing", "正在刷新 Jellyfin"),
    "completed": ("completed", "后处理完成"),
}


def subscription_task_download_state(task_status: str) -> tuple[str, str] | None:
    return SUBSCRIPTION_TASK_DOWNLOAD_STATES.get(str(task_status or ""))


@dataclass(frozen=True)
class SubscriptionLibrary:
    services: ControllerServices
    find_jellyfin_match: Callable[..., dict[str, str] | None]

    def active_media_version_for_av(self, av_id: str) -> dict[str, Any] | None:
        target = canonical_av_id(av_id)
        if not target:
            return None
        post = self.services.postprocess()
        direct = post.active_version(target)
        if direct and Path(str(direct.get("path") or "")).is_file():
            return direct
        for version in post.list_versions(limit=500):
            if str(version.get("status") or "") != "active":
                continue
            if not record_matches_av_id(version, target):
                continue
            if Path(str(version.get("path") or "")).is_file():
                return version
        return None

    def managed_output_file_for_av(self, av_id: str) -> str:
        target = canonical_av_id(av_id)
        if not target:
            return ""
        output_root = Path(str(self.services.postprocess().get_settings().get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
        movie_dir = output_root / target
        if not movie_dir.is_dir():
            return ""
        candidates: list[Path] = []
        try:
            for path in movie_dir.iterdir():
                if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                    candidates.append(path)
        except OSError:
            return ""
        if not candidates:
            return ""
        matching = [path for path in candidates if record_matches_av_id({"path": str(path)}, target)]
        choices = matching or candidates
        try:
            return str(max(choices, key=lambda path: path.stat().st_size))
        except OSError:
            return ""

    def _select_acquisition(
        self, av: dict[str, Any], tasks: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return the linked task and whether a new acquisition must be held for review."""
        target = canonical_av_id(av.get("id"))
        if not target:
            return None, False
        post = self.services.postprocess()
        if tasks is None:
            tasks = post.tasks_for_av(target)
        preferred = str(av.get("qb_hash") or "").strip().lower()
        candidates: list[tuple[int, dict[str, Any]]] = []
        for task in tasks:
            if inferred_record_av_id(task) != target or is_repair_task(task):
                continue
            status = task.get("status")
            acquired = task.get("torrent_hash") or task.get("input_path") or task.get("output_path")
            if status == "completed":
                candidates.append((1, task))
            elif status in {"failed", "conflict"} and acquired:
                candidates.append((2, task))
            elif status not in TERMINAL_TASK_STATUSES and acquired:
                candidates.append((0, task))
        if preferred:
            linked = [item for item in candidates if str(item[1].get("torrent_hash") or "").lower() == preferred]
            if linked:
                candidates = linked
            else:
                torrent = post.get_qb_torrent(preferred)
                if (torrent and canonical_av_id(torrent.get("av_id")) == target
                        and torrent.get("status") not in {"ignored", "missing"}):
                    return None, True
        if not candidates:
            return None, False
        candidates.sort(key=lambda item: (item[0], -float(item[1].get("updated_at") or 0)))
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0] == 0:
            return None, True
        return candidates[0][1], False

    def related_postprocess_task_for_av(self, av_id: str, qb_hash: str = "") -> dict[str, Any] | None:
        return self._select_acquisition({"id": av_id, "qb_hash": qb_hash})[0]

    def update_subscription_record(self, av: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        if all(av.get(key) == value for key, value in payload.items()):
            return {**av, **payload}
        av_id = str(av.get("id") or "")
        saved = self.services.subscriptions().update_av_download(av_id, payload)
        if saved:
            return saved
        return {**av, **payload}

    def mark_subscription_in_library(
        self,
        av: dict[str, Any],
        *,
        path: str = "",
        message: str,
        jellyfin_item_id: str = "",
        jellyfin_item_name: str = "",
        download_status: str = "completed",
        confirmation_source: str = "jellyfin",
    ) -> dict[str, Any]:
        now = time.time()
        payload: dict[str, Any] = {
            "status": "in_library",
            "library_status": "in_library",
            "download_status": download_status,
            "download_message": message,
            "downloaded_at": float(av.get("downloaded_at") or now),
            "library_checked_at": now,
            "library_confirmed_at": float(av.get("library_confirmed_at") or now),
            "library_confirmation_source": confirmation_source,
        }
        if path:
            payload["jellyfin_path"] = path
        if jellyfin_item_id:
            payload["jellyfin_item_id"] = jellyfin_item_id
        if jellyfin_item_name:
            payload["jellyfin_item_name"] = jellyfin_item_name
        return self.update_subscription_record(av, payload)

    def mark_subscription_media_available(
        self,
        av: dict[str, Any],
        *,
        path: str,
        message: str,
        download_status: str = "downloaded",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "download_status": download_status,
            "download_message": message,
            "downloaded_at": float(av.get("downloaded_at") or time.time()),
        }
        if path:
            payload["jellyfin_path"] = path
        if not subscription_is_in_library(av):
            payload.update({"status": "pending", "library_status": str(av.get("library_status") or "unknown")})
        return self.update_subscription_record(av, payload)

    def reconcile_subscription_existing_media(self, av: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        av_id = str(av.get("id") or "")
        if subscription_is_in_library(av):
            updated = self.mark_subscription_in_library(
                av,
                path=str(av.get("jellyfin_path") or ""),
                message=str(av.get("download_message") or "Jellyfin 已确认入库"),
                jellyfin_item_id=str(av.get("jellyfin_item_id") or ""),
                jellyfin_item_name=str(av.get("jellyfin_item_name") or ""),
                download_status=str(av.get("download_status") or "completed"),
                confirmation_source=str(av.get("library_confirmation_source") or "legacy"),
            )
            return updated, {"av_id": av_id, "status": "in_library", "message": updated.get("download_message", "")}
        version = self.active_media_version_for_av(av_id)
        if version:
            path = str(version.get("path") or "")
            updated = self.mark_subscription_media_available(av, path=path, message="媒体文件已可用，等待 Jellyfin 确认")
            return updated, {
                "av_id": av_id,
                "status": "available",
                "message": updated.get("download_message", ""),
                "version_id": version.get("id", ""),
                "path": path,
            }

        managed_path = self.managed_output_file_for_av(av_id)
        if managed_path:
            updated = self.mark_subscription_media_available(av, path=managed_path, message="托管目录已有媒体文件，等待 Jellyfin 确认")
            return updated, {
                "av_id": av_id,
                "status": "available",
                "message": updated.get("download_message", ""),
                "path": managed_path,
            }

        task, held = self._select_acquisition(av)
        if held:
            return av, {"av_id": av_id, "status": "conflict", "message": "请先核对同番号任务与种子关联"}
        if not task:
            return av, None
        task_status = str(task.get("status") or "")
        acquired_path = subscription_task_media_path(task)
        if acquired_path:
            download_status, task_message = subscription_task_download_state(task_status) or (
                "downloaded",
                "媒体文件已下载，等待后处理",
            )
            updated = self.mark_subscription_media_available(
                av,
                path=acquired_path,
                message=task_message,
                download_status=download_status,
            )
            return updated, {
                "av_id": av_id,
                "status": "available",
                "message": updated.get("download_message", ""),
                "task_id": task.get("id", ""),
                "path": acquired_path,
                "postprocess_status": task_status,
            }
        if task_status == "completed":
            output_path = str(task.get("output_path") or "")
            if output_path and Path(output_path).is_file():
                updated = self.mark_subscription_media_available(av, path=output_path, message="后处理已完成，等待 Jellyfin 确认", download_status="completed")
                return updated, {
                    "av_id": av_id,
                    "status": "available",
                    "message": updated.get("download_message", ""),
                    "task_id": task.get("id", ""),
                    "path": output_path,
                }
            message = "同番号后处理任务标记完成，但成品文件不存在，请先检查后处理记录"
            updated = self.update_subscription_record(av, {"download_status": "error", "download_message": message})
            return updated, {"av_id": av_id, "status": "existing_failed", "message": message, "task_id": task.get("id", "")}
        if task_status not in {"failed", "ignored", "expired", "conflict"}:
            updated = self._apply_task_state(av, task) or av
            return updated, {
                "av_id": av_id,
                "status": "active",
                "message": str(updated.get("download_message") or "同番号已有下载或后处理任务"),
                "task_id": task.get("id", ""),
            }
        message = str(task.get("error_message") or "同番号已有失败的后处理任务，请从后处理任务重试")
        updated = self.update_subscription_record(av, {
            "download_status": "error",
            "download_message": f"已有同番号后处理任务失败：{message}",
            "qb_hash": str(task.get("torrent_hash") or av.get("qb_hash") or ""),
        })
        return updated, {
            "av_id": av_id,
            "status": "existing_failed",
            "message": updated.get("download_message", ""),
            "task_id": task.get("id", ""),
            "error_code": task.get("error_code", ""),
        }

    def apply_jellyfin_status(
        self,
        av: dict[str, Any],
        *,
        arm_library_notification: bool = False,
        confirmation_source: str = "baseline",
    ) -> dict[str, Any]:
        jellyfin = self.services.system_settings().get().get("jellyfin", {})
        if not jellyfin.get("dedupe_enabled", True):
            self.services.log("info", "jellyfin", "跳过 Jellyfin 查重：未启用", {"stage": "jellyfin_skip", "av_id": av.get("id", "")})
            return {"status": "disabled"}
        if av.get("download_status") == "dedupe_error" and not (jellyfin.get("url") and jellyfin.get("api_key")):
            return {"status": "error", "message": "请先配置 Jellyfin 地址和 API Key"}
        self.services.log("info", "jellyfin", "开始 Jellyfin 查重", {
            "stage": "jellyfin_start",
            "av_id": av.get("id", ""),
            "library": jellyfin.get("library_name") or jellyfin.get("library_id") or "全部媒体库",
        })
        try:
            match = self.find_jellyfin_match(
                str(av.get("id") or ""),
                str(av.get("title") or ""),
                jellyfin,
                raise_errors=True,
            )
        except RuntimeError as exc:
            message = str(exc)
            self.services.log("error", "jellyfin", "Jellyfin 查重失败，暂停 MTeam 下载", {
                "stage": "jellyfin_lookup_error",
                "av_id": av.get("id", ""),
                "error": message,
            })
            return {"status": "error", "message": message}
        if not match:
            av["library_checked_at"] = time.time()
            if not subscription_is_in_library(av):
                av["status"] = "pending"
                av["library_status"] = "not_in_library"
                if av.get("download_status") == "dedupe_error":
                    av["download_status"] = ""
                    av["download_message"] = "Jellyfin 查重通过，未找到同番号影片"
                if arm_library_notification:
                    av["library_notification_armed"] = True
            self.services.log("info", "jellyfin", "Jellyfin 未入库", {"stage": "jellyfin_miss", "av_id": av.get("id", "")})
            return {"status": "not_found"}
        now = time.time()
        av["status"] = "in_library"
        av["library_status"] = "in_library"
        av["download_status"] = "completed"
        av["download_message"] = "Jellyfin 已确认，订阅已入库"
        av["downloaded_at"] = float(av.get("downloaded_at") or time.time())
        av["jellyfin_item_id"] = match.get("id", "")
        av["jellyfin_item_name"] = match.get("name", "")
        av["jellyfin_path"] = match.get("path", "")
        av["library_checked_at"] = now
        av["library_confirmed_at"] = float(av.get("library_confirmed_at") or now)
        av["library_confirmation_source"] = confirmation_source
        self.services.log("info", "jellyfin", "Jellyfin 查重命中，订阅标记已入库", {"av_id": av.get("id", ""), "item": match.get("name", ""), "path": match.get("path", "")})
        return {"status": "found", "match": match}

    def notify_subscription_in_library(
        self,
        av: dict[str, Any],
        *,
        notification_key: str = "",
    ) -> dict[str, Any]:
        if not bool(av.get("library_notification_armed")):
            return av
        key = str(notification_key or av.get("jellyfin_item_id") or av.get("jellyfin_path") or av.get("id") or "")
        if not key or str(av.get("library_notification_key") or "") == key:
            return av
        self.services.notify("subscription_in_library", {
            "status": "in_library",
            "title": str(av.get("title") or av.get("id") or ""),
            "detail": f"{av.get('id', '')} 已入库，可在 Jellyfin 播放",
            "av_id": av.get("id", ""),
            "path": av.get("jellyfin_path", ""),
            "file_name": notification_filename(av.get("jellyfin_path"), str(av.get("id") or "")),
            "save_path": notification_parent_path(av.get("jellyfin_path"), ""),
            "cover": av.get("cover") or av.get("cover_url") or "",
            "notification_key": key,
        })
        return self.update_subscription_record(av, {
            "library_notification_armed": False,
            "library_notification_key": key,
            "library_notified_at": time.time(),
        })

    def notify_wash_completed(self, av: dict[str, Any], *, task_id: str, path: str) -> dict[str, Any]:
        wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
        key = str(task_id or path or "")
        if not key or str(wash.get("completion_notification_key") or "") == key:
            return av
        self.services.notify("wash_completed", {
            "status": "completed",
            "title": str(av.get("title") or av.get("id") or ""),
            "detail": f"{av.get('id', '')} 洗版完成，新版本已激活",
            "av_id": av.get("id", ""),
            "task_id": task_id,
            "path": path,
            "file_name": notification_filename(path, str(av.get("id") or "")),
            "save_path": notification_parent_path(path, ""),
            "cover": av.get("cover") or av.get("cover_url") or "",
        })
        saved = self.services.subscriptions().update_av_wash(str(av.get("id") or ""), {
            "mode": str(wash.get("mode") or "chinese"),
            "status": str(wash.get("status") or "completed"),
            "completion_notification_key": key,
            "completion_notified_at": time.time(),
        })
        return saved or av

    def refresh_subscription_library_status(
        self,
        av: dict[str, Any],
        *,
        include_existing: bool = True,
        transition_source: str = "reconciliation",
        notification_key: str = "",
        before_download: bool = False,
    ) -> dict[str, Any]:
        if include_existing:
            reconciled, handled = self.reconcile_subscription_existing_media(av)
            if handled:
                return reconciled
        probe = dict(av)
        baseline = transition_source == "baseline"
        lookup = self.apply_jellyfin_status(
            probe,
            arm_library_notification=baseline,
            confirmation_source=transition_source,
        )
        if lookup.get("status") == "error":
            if baseline or before_download:
                return self.update_subscription_record(av, {
                    "download_status": "dedupe_error",
                    "download_message": f"Jellyfin 查重失败，已暂停下载：{lookup.get('message') or '连接异常'}",
                })
            return av
        if lookup.get("status") == "not_found":
            changes = {
                "status": probe.get("status", "pending"),
                "library_status": probe.get("library_status", "not_in_library"),
                "library_checked_at": probe.get("library_checked_at", time.time()),
                "library_notification_armed": bool(probe.get("library_notification_armed")),
            }
            if av.get("download_status") == "dedupe_error" and not probe.get("download_status"):
                changes.update(download_status="", download_message=probe["download_message"])
            return self.update_subscription_record(av, changes)
        if probe.get("status") == "in_library" and probe.get("library_status") == "in_library":
            saved = self.update_subscription_record(av, {
                "status": "in_library",
                "library_status": "in_library",
                "download_status": "completed",
                "download_message": probe.get("download_message", "Jellyfin 已确认，订阅已入库"),
                "downloaded_at": probe.get("downloaded_at", time.time()),
                "jellyfin_item_id": probe.get("jellyfin_item_id", ""),
                "jellyfin_item_name": probe.get("jellyfin_item_name", ""),
                "jellyfin_path": probe.get("jellyfin_path", ""),
                "library_checked_at": probe.get("library_checked_at", time.time()),
                "library_confirmed_at": probe.get("library_confirmed_at", time.time()),
                "library_confirmation_source": transition_source,
            })
            in_library = saved or probe
            if not subscription_is_in_library(av) and transition_source not in {"baseline", "reconciliation", "migration"}:
                in_library = self.notify_subscription_in_library(in_library, notification_key=notification_key)
            return in_library
        return av

    def sync_subscription_task_state(self, task: dict[str, Any]) -> dict[str, Any] | None:
        if is_repair_task(task):
            return None
        if str(task.get("task_type") or "") not in {"subscription", "external_qb"}:
            return None
        av_id = str(task.get("av_id") or "")
        service = self.services.subscriptions()
        current = next((item for item in service.get_subscribed_av() if str(item.get("id") or "") == av_id), None)
        if not current or subscription_is_in_library(current):
            return None
        selected, held = self._select_acquisition(current)
        if held or (selected and selected["id"] != task["id"]):
            return None
        return self._apply_task_state(current, task)

    def _apply_task_state(self, current: dict[str, Any], task: dict[str, Any]) -> dict[str, Any] | None:
        if task.get("task_type") not in {"subscription", "external_qb"} or is_repair_task(task):
            return None
        service = self.services.subscriptions()
        av_id = current["id"]
        task_status = str(task.get("status") or "")
        mapped = subscription_task_download_state(task_status)
        if not mapped:
            if task_status in {"failed", "conflict"}:
                mapped = ("error", str(task.get("error_message") or "下载或后处理失败"))
            else:
                return None
        download_status, message = mapped
        payload: dict[str, Any] = {}
        if str(current.get("download_status") or "") != download_status:
            payload.update({"download_status": download_status, "download_message": message})
        if task.get("torrent_hash"):
            if str(current.get("qb_hash") or "") != str(task.get("torrent_hash") or ""):
                payload["qb_hash"] = task.get("torrent_hash")
        acquired_path = subscription_task_media_path(task)
        if acquired_path:
            if str(current.get("jellyfin_path") or "") != acquired_path:
                payload["jellyfin_path"] = acquired_path
            if not current.get("downloaded_at"):
                payload["downloaded_at"] = time.time()
        if task_status == "completed":
            payload.update({
                "download_status": "completed",
                "download_message": "后处理完成，等待 Jellyfin 确认",
                "downloaded_at": current.get("downloaded_at") or task.get("finished_at") or time.time(),
            })
            if task.get("output_path"):
                payload["jellyfin_path"] = task.get("output_path")
        if all(current.get(key) == value for key, value in payload.items()):
            return None
        return service.update_av_download(av_id, payload)

    def sync_subscription_postprocess_states(self) -> int:
        changed = 0
        grouped: dict[str, list[dict[str, Any]]] = {}
        for task in self.services.postprocess().list_tasks(limit=None, automatic_only=True):
            if task.get("task_type") in {"subscription", "external_qb"} and not is_repair_task(task):
                grouped.setdefault(inferred_record_av_id(task), []).append(task)
        for current in self.services.subscriptions().get_subscribed_av():
            # Historic task snapshots must not replace a confirmed library path or state.
            if subscription_is_in_library(current):
                continue
            tasks = grouped.get(canonical_av_id(current.get("id")), [])
            if not any(item["task_type"] == "subscription" for item in tasks):
                continue
            task, held = self._select_acquisition(current, tasks)
            if held:
                continue
            if not task:
                task = next(item for item in tasks if item["task_type"] == "subscription")
            updated = self._apply_task_state(current, task)
            if updated:
                changed += 1
            current = updated or current
            task_status = str(task.get("status") or "")
            media_available = bool(subscription_task_media_path(task)) or (
                task_status == "completed" and bool(task.get("output_path"))
            )
            if current and media_available and not subscription_is_in_library(current):
                refreshed = self.refresh_subscription_library_status(
                    current,
                    include_existing=False,
                    transition_source="migration" if queue_resume_time(task) else "postprocess_poll",
                    notification_key=str(task.get("id") or task.get("output_path") or task.get("input_path") or ""),
                )
                if subscription_is_in_library(refreshed) and not subscription_is_in_library(current):
                    changed += 1
        return changed
