"""Serialize acquisitions by catalog ID, select torrents and bind downloads to tasks."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..catalog import GLOBAL_MAX_COACTORS
from ..dependencies import ControllerServices
from ..mteam_service import download_mteam_torrent
from ..postprocessing.qbittorrent import TorrentClient, validate_standard_content
from ..subscription_status import subscription_is_in_library
from ..torrents import (
    choose_mteam_torrent,
    filter_mteam_results,
    mteam_filter_audit,
    summarize_mteam_candidates,
)
from ..wechat import format_wechat_mteam_size
from .library import SubscriptionLibrary, inferred_record_av_id
from .selection import SubscriptionSelection
from .release import rank_releases, release_profile
from . import release_policy
from .wash import WashRequests, wash_filters_for_mode
from . import trial, resident


subscription_download_locks_guard = threading.RLock()
subscription_download_locks: dict[str, threading.RLock] = {}


def subscription_download_lock(av_id: str) -> threading.RLock:
    key = str(av_id or "").strip().upper()
    with subscription_download_locks_guard:
        lock = subscription_download_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            subscription_download_locks[key] = lock
        return lock


def merge_qb_tags(config_tags: Any, required_tags: Any) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    raw_parts: list[Any] = []
    if isinstance(config_tags, list):
        raw_parts.extend(config_tags)
    else:
        raw_parts.extend(str(config_tags or "").replace("\n", ",").split(","))
    if isinstance(required_tags, list):
        raw_parts.extend(required_tags)
    else:
        raw_parts.extend(str(required_tags or "").replace("\n", ",").split(","))
    for item in raw_parts:
        text = str(item or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            merged.append(text)
    return ",".join(merged)


@dataclass(frozen=True)
class SubscriptionAcquisition:
    services: ControllerServices
    search_mteam: Callable[..., dict[str, Any]]
    subscription_library: SubscriptionLibrary
    subscription_selection: SubscriptionSelection
    torrent_client: TorrentClient
    wash_requests: WashRequests

    def bind_qb_to_postprocess_task(self, task: dict[str, Any], qb_result: dict[str, Any], qb_config: dict[str, Any]) -> dict[str, Any]:
        torrent_hash = str(qb_result.get("hash") or "")
        if not torrent_hash or not task:
            return {"status": "skipped", "reason": "missing_hash_or_task"}
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        existing_qb = post.get_qb_torrent(torrent_hash)
        if existing_qb and str(existing_qb.get("task_id") or "") != task_id:
            existing_task = post.get_task(str(existing_qb.get("task_id") or ""))
            current_av_id = inferred_record_av_id(task)
            existing_av_id = inferred_record_av_id(existing_task or existing_qb)
            if current_av_id and current_av_id == existing_av_id:
                message = "同番号种子已由现有后处理任务接管，复用现有任务状态"
                post.update_task(
                    task_id,
                    status="ignored",
                    error_code="same_av_qb_reused",
                    error_message=message,
                )
                post.add_event(task_id, "info", "same_av_qb_reused", message, {
                    "torrent_hash": torrent_hash,
                    "existing_task_id": existing_qb.get("task_id", ""),
                    "existing_av_id": existing_av_id,
                    "current_task_id": task_id,
                    "current_av_id": current_av_id,
                })
                return {
                    "status": "reused",
                    "reason": "same_av_qb_reused",
                    "existing": existing_qb,
                    "existing_task": existing_task or {},
                }
            post.update_task(
                task_id,
                status="conflict",
                error_code="torrent_hash_conflict",
                error_message="qB torrent_hash 已绑定到其他后处理任务",
            )
            post.add_event(task_id, "error", "torrent_hash_conflict", "qB torrent_hash 已绑定到其他后处理任务，拒绝重绑", {
                "torrent_hash": torrent_hash,
                "existing_task_id": existing_qb.get("task_id", ""),
                "existing_av_id": existing_qb.get("av_id", ""),
                "current_task_id": task_id,
                "current_av_id": task.get("av_id", ""),
            })
            return {"status": "conflict", "reason": "torrent_hash_conflict", "existing": existing_qb}
        post.bind_qb_torrent(
            task_id=task_id,
            av_id=str(task.get("av_id") or ""),
            torrent_hash=torrent_hash,
            category=str(qb_config.get("category") or ""),
            tags=str(qb_config.get("tags") or ""),
            save_path=str(qb_config.get("save_path") or ""),
            status="torrent_pushed" if qb_result.get("status") in {"ok", "exists", "sent"} else "failed",
            data={
                "qb_message": qb_result.get("message", ""),
                "qb_status": qb_result.get("status", ""),
                "category_result": qb_result.get("category_result", {}),
                "label_result": qb_result.get("label_result", {}),
            },
        )
        post.add_event(str(task.get("id") or ""), "info", "qb_bound", "qB 种子已绑定到后处理任务", {
            "av_id": task.get("av_id", ""),
            "torrent_hash": torrent_hash,
            "qb_status": qb_result.get("status", ""),
            "qb_message": qb_result.get("message", ""),
            "category": qb_config.get("category", ""),
            "tags": qb_config.get("tags", ""),
            "save_path": qb_config.get("save_path", ""),
            "category_result": qb_result.get("category_result", {}),
            "label_result": qb_result.get("label_result", {}),
        })
        return {"status": "bound", "torrent_hash": torrent_hash}

    def postprocess_qb_config(self, qb_config: dict[str, Any]) -> dict[str, Any]:
        merged = dict(qb_config or {})
        post_settings = self.services.postprocess().get_settings()
        if not str(merged.get("save_path") or "").strip():
            merged["save_path"] = str(post_settings.get("download_dir") or "")
        if not str(merged.get("category") or "").strip():
            categories = post_settings.get("allowed_categories") or []
            if categories:
                merged["category"] = str(categories[0])
        merged["tags"] = merge_qb_tags(merged.get("tags"), post_settings.get("required_tags"))
        return merged

    def download_av_from_mteam(self, av: dict[str, Any], *, save_to_subscription: bool = True, post_task: dict[str, Any] | None = None, single_trial=None) -> dict[str, Any]:
        av_id = str(av.get("id") or "").strip()
        with subscription_download_lock(av_id):
            if getattr(self.services.subscriptions(), "download_blocked", lambda _: False)(av_id) is True:
                return {"status": "skipped", "message": "已列入不再下载", "av_id": av_id}
            return self._download_av_from_mteam(av, save_to_subscription=save_to_subscription, post_task=post_task, single_trial=single_trial)

    def _download_av_from_mteam(self, av: dict[str, Any], *, save_to_subscription: bool = True, post_task: dict[str, Any] | None = None, single_trial=None) -> dict[str, Any]:
        av_id = str(av.get("id") or "").strip()
        result: dict[str, Any] = {"av_id": av_id, "status": "skipped", "message": ""}
        if not av_id:
            result["message"] = "缺少番号"
            return result
        if save_to_subscription:
            av, existing_result = self.subscription_library.reconcile_subscription_existing_media(av)
            if existing_result:
                self.services.log("info", "download", "复用同番号现有媒体或后处理状态，跳过重复下载", {
                    "stage": "download_reuse_existing",
                    "av_id": av_id,
                    "status": existing_result.get("status", ""),
                    "task_id": existing_result.get("task_id", ""),
                    "version_id": existing_result.get("version_id", ""),
                })
                if existing_result.get("status") != "available":
                    return existing_result
                transition_source = "poll" if av.get("library_checked_at") else "baseline"
                av = self.subscription_library.refresh_subscription_library_status(
                    av,
                    include_existing=False,
                    transition_source=transition_source,
                    notification_key=str(existing_result.get("task_id") or existing_result.get("version_id") or existing_result.get("path") or ""),
                )
                if subscription_is_in_library(av):
                    return {**existing_result, "status": "in_library", "message": str(av.get("download_message") or "Jellyfin 已确认入库")}
                return existing_result
            transition_source = "poll" if av.get("library_checked_at") else "baseline"
            av = self.subscription_library.refresh_subscription_library_status(
                av, include_existing=False, transition_source=transition_source, before_download=True,
            )
            if str(av.get("download_status") or "") == "dedupe_error":
                message = str(av.get("download_message") or "Jellyfin 查重失败，已暂停下载")
                result.update({"status": "dedupe_error", "message": message})
                return result
        if subscription_is_in_library(av):
            result.update({"status": "in_library", "message": "Jellyfin 已入库，跳过下载"})
            self.services.log("info", "download", "跳过下载：订阅已入库", {"stage": "download_skip_library", "av_id": av_id})
            return result
        verification = self.subscription_selection.actor_limit_verification(av, context="mteam_download")
        if not verification["ok"]:
            message = str(verification.get("reason") or f"超过全局 {GLOBAL_MAX_COACTORS} 人共演限制，跳过下载")
            result.update({"status": "skipped", "message": message})
            if save_to_subscription:
                self.services.subscriptions().update_av_download(av_id, {"download_status": "skipped", "download_message": message})
            self.services.log("info", "download", "跳过下载：超过共演人数限制", {
                "stage": "download_skip_actor_limit",
                "av_id": av_id,
                "actor_count": verification.get("actor_count"),
                "max_coactors": verification.get("max_coactors"),
            })
            return result
        av = verification["payload"]

        settings_data = self.services.system_settings().get()
        service = self.services.subscriptions()
        existing_task = post_task or self.services.postprocess().find_active_task(av_id, "subscription")
        if existing_task and str(existing_task.get("status") or "") not in {"completed", "failed", "ignored", "expired", "conflict"}:
            if str(existing_task.get("torrent_hash") or "") or str(existing_task.get("input_path") or ""):
                self.subscription_library.sync_subscription_task_state(existing_task)
                return {
                    "av_id": av_id,
                    "status": "active",
                    "message": "已有下载或后处理任务，跳过重复推送",
                    "task_id": existing_task.get("id", ""),
                }
        post_task = post_task if post_task and str(post_task.get("id") or "") else None
        self.services.log("info", "mteam", "开始搜索 MTeam 资源", {"stage": "mteam_search_start", "av_id": av_id})
        standard_queue = bool((single_trial or {}).get("resident"))
        smart_preview = not single_trial and resident.enabled()
        strategy = release_policy.load()["settings"] if standard_queue or smart_preview else None
        mteam_result = self.search_mteam(av_id, settings_data, limit=20 if standard_queue or smart_preview else 8)
        torrents_all = mteam_result.get("results") or []
        if single_trial or smart_preview:
            torrents_all = [item for item in torrents_all if trial.matches_title(av_id, item)]
            if standard_queue or smart_preview:
                torrents_all = rank_releases(torrents_all, strategy)
        filters = av.get("filters") if isinstance(av.get("filters"), dict) else {}
        subscription_mode = str(av.get("subscription_mode") or "strict")
        torrents = filter_mteam_results(torrents_all, filters)
        if not torrents and torrents_all and subscription_mode == "predownload":
            self.services.log("info", "mteam", "MTeam 过滤无匹配，预下载模式尝试使用原始结果", {
                "stage": "mteam_filter_fallback",
                "av_id": av_id,
                "total": len(torrents_all),
            })
            torrents = torrents_all
        if not torrents:
            message = str(mteam_result.get("message") or "MTeam 没有匹配资源")
            if torrents_all:
                message = "MTeam 有资源，但不符合当前订阅过滤条件"
            self.services.log("error", "mteam", "MTeam 未找到资源", {"stage": "mteam_search_empty", "av_id": av_id, "message": message, "raw_count": len(torrents_all)})
            if save_to_subscription:
                service.update_av_download(av_id, {"download_status": "not_found", "download_message": message})
            if post_task:
                self.services.postprocess().update_task(
                    str(post_task["id"]),
                    status="failed",
                    error_code="mteam_not_found",
                    error_message=message,
                )
            return {"av_id": av_id, "status": "not_found", "message": message}

        torrent = choose_mteam_torrent(av_id, torrents)
        torrent_id = str(torrent.get("id") or "")
        torrent_title = str(torrent.get("title") or "")
        if single_trial:
            trial.check_settings(self.services, single_trial)
            if av.get("library_status") != "not_in_library" or existing_task or post_task:
                raise RuntimeError("查重未通过或已有后处理任务")
        if torrent_id and (resident.enabled() or os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1") and not single_trial:
            message = f"订阅预览命中 {len(torrents)} 条资源，未下载或推送到 qBittorrent"
            if save_to_subscription:
                service.update_av_download(av_id, {
                    "download_status": "skipped", "download_message": message,
                    "mteam_torrent_id": torrent_id, "mteam_torrent_title": torrent_title,
                })
            if post_task:
                self.services.postprocess().update_task(post_task["id"], status="ignored", error_message=message)
            return {"av_id": av_id, "status": "skipped", "message": message}
        prepared = None
        selection = {}
        if standard_queue:
            # Reject an unsupported release before creating a permanent task. The torrent
            # bytes used for preflight must be the same ones sent to the download client.
            for candidate in torrents:
                if not candidate.get("id"):
                    continue
                result = download_mteam_torrent(str(candidate["id"]), settings_data, single_trial=True)
                try:
                    original_name = validate_standard_content(result[0], single_trial)
                except (KeyError, ValueError, TypeError):
                    continue
                torrent = candidate
                profile = release_policy.classify(release_profile(candidate, original_name or ""),strategy)
                profile["selected_tier"] = release_policy.classify(release_profile(candidate),strategy)["tier"]
                selection["release_profile"] = profile
                torrent_title = str(candidate.get("title") or "")
                torrent_id, prepared = str(candidate["id"]), result
                break
            if not prepared:
                message = "未找到符合标准库要求的单片 MP4/MKV，将继续订阅"
                service.update_av_download(av_id, dict(download_status="not_found", download_message=message))
                return {"av_id": av_id, "status": "not_found", "message": message}
        self.services.notify("mteam_found", {
            "status": "found",
            "title": str(av.get("title") or av_id),
            "detail": f"{av_id} 命中 MTeam：{torrent_title}",
            "av_id": av_id,
            "torrent_id": torrent_id,
            "torrent_title": torrent_title,
        })
        if save_to_subscription:
            post_task = post_task or self.wash_requests.create_subscription_postprocess_task(av)
            self.services.postprocess().update_task(post_task["id"], status="mteam_searching", error_code="", error_message="")
            self.services.postprocess().update_task(
                post_task["id"],
                data={
                    "mteam_keyword": av_id,
                    "mteam_raw_count": len(torrents_all),
                    "mteam_filtered_count": len(torrents),
                    "selected_torrent_id": torrent_id,
                    "selected_torrent_title": torrent_title,
                    **selection,
                },
            )
            self.services.postprocess().add_event(post_task["id"], "info", "mteam_filter_done", "普通订阅 MTeam 搜索和过滤完成", {
                "av_id": av_id,
                "mteam_keyword": av_id,
                "mteam_raw_count": len(torrents_all),
                "mteam_filtered_count": len(torrents),
                "filters": filters,
                "selected_torrent_id": torrent_id,
                "selected_torrent_title": torrent_title,
                **selection,
                "candidates": summarize_mteam_candidates(torrents_all),
                "matched": summarize_mteam_candidates(torrents),
                "filter_audit": mteam_filter_audit(torrents_all, filters),
            })
            if selection:
                p = selection["release_profile"]
                label = p["edition"] + (" + 中字" if p["source_chinese"] else "")
                self.services.postprocess().add_event(post_task["id"], "info", "release_selected",
                    f"{p['strategy']}选中{label}，搜索排名等级 {p['selected_tier']}，做种 {p['seeders']}", selection)
        if not torrent_id:
            message = "MTeam 结果缺少种子 ID"
            self.services.log("error", "mteam", message, {"stage": "mteam_missing_id", "av_id": av_id, "title": torrent_title})
            if save_to_subscription:
                service.update_av_download(av_id, {"download_status": "error", "download_message": message})
            if post_task:
                self.services.postprocess().update_task(
                    post_task["id"],
                    status="failed",
                    error_code="mteam_missing_id",
                    error_message=message,
                )
            self.services.notify("task_failed", {
                "status": "failed",
                "title": f"MTeam 资源异常：{av_id}",
                "detail": message,
                "av_id": av_id,
                "torrent_title": torrent_title,
            })
            return {"av_id": av_id, "status": "error", "message": message}

        self.services.log("info", "mteam", "开始下载 MTeam 种子文件", {"stage": "mteam_torrent_download_start", "av_id": av_id, "torrent_id": torrent_id, "title": torrent_title})
        try:
            if single_trial:
                qb_config = trial.download_config(self.services, single_trial, post_task)
                torrent_bytes, filename = prepared or download_mteam_torrent(torrent_id, settings_data, single_trial=True)
            else:
                torrent_bytes, filename = download_mteam_torrent(torrent_id, settings_data)
                qb_config = self.postprocess_qb_config(settings_data.get("qbittorrent", {})) if post_task else settings_data.get("qbittorrent", {})
            self.services.log("info", "qbittorrent", "开始推送种子到 qBittorrent", {"stage": "qb_add_start", "av_id": av_id, "torrent_id": torrent_id, "filename": filename})
            if single_trial:
                qb_result = self.torrent_client.add_new_trial(torrent_bytes, qb_config, single_trial, post_task["id"])
            else:
                qb_result = self.torrent_client.add_torrent_to_qbittorrent(torrent_bytes, filename, qb_config)
            bind_result = {"status": "skipped"}
            if post_task:
                bind_result = self.bind_qb_to_postprocess_task(post_task, qb_result, qb_config)
            qb_status = str(qb_result.get("status") or "ok")
            if bind_result.get("status") == "reused":
                updated, existing_result = self.subscription_library.reconcile_subscription_existing_media(av)
                existing_result = existing_result or {
                    "av_id": av_id,
                    "status": "active",
                    "message": "同番号种子已由现有后处理任务接管",
                }
                self.services.log("info", "download", "同番号 qB 种子已存在，复用现有后处理任务", {
                    "stage": "download_qb_same_av_reused",
                    "av_id": av_id,
                    "torrent_id": torrent_id,
                    "hash": qb_result.get("hash", ""),
                    "existing_task_id": bind_result.get("existing", {}).get("task_id", ""),
                    "status": existing_result.get("status", ""),
                })
                return {**existing_result, "subscription": updated, "torrent": torrent}
            if bind_result.get("status") == "conflict":
                message = "qB torrent_hash 已绑定到其他后处理任务"
                if save_to_subscription:
                    service.update_av_download(av_id, {
                        "download_status": "error",
                        "download_message": message,
                        "mteam_torrent_id": torrent_id,
                        "mteam_torrent_title": torrent_title,
                        "qb_hash": qb_result.get("hash", ""),
                        "downloaded_at": time.time(),
                    })
                self.services.log("error", "download", "下载链路绑定 qB hash 冲突", {
                    "stage": "download_qb_hash_conflict",
                    "av_id": av_id,
                    "torrent_id": torrent_id,
                    "hash": qb_result.get("hash", ""),
                })
                self.services.notify("task_failed", {
                    "status": "conflict",
                    "title": f"下载链路冲突：{av_id}",
                    "detail": message,
                    "av_id": av_id,
                    "torrent_id": torrent_id,
                    "torrent_title": torrent_title,
                })
                return {"av_id": av_id, "status": "conflict", "message": message, "torrent": torrent}
            qb_accepted = qb_status in ("ok", "exists", "sent")
            payload = {
                "status": str(av.get("status") or "pending"),
                "download_status": "downloading" if qb_accepted else qb_status,
                "download_message": qb_result.get("message", "已发送到 qBittorrent"),
                "mteam_torrent_id": torrent_id,
                "mteam_torrent_title": torrent_title,
                "qb_hash": qb_result.get("hash", ""),
                "downloaded_at": time.time(),
            }
            if save_to_subscription:
                saved = service.update_av_download(av_id, payload)
                if single_trial and bind_result["status"] == "bound":
                    if not saved or saved.get("qb_hash") != single_trial["hash"]:
                        raise RuntimeError("未能确认订阅绑定，请核对本次推送")
                    trial.update(single_trial, "downloading", message="新种子已提交，只跟踪本次下载")
            self.services.log("info", "download", "下载链路完成", {
                "stage": "download_done",
                "av_id": av_id,
                "title": str(av.get("title") or av_id),
                "torrent_id": torrent_id,
                "torrent_title": torrent_title,
                "status": qb_status,
                "message": payload["download_message"],
                "site": "馒头",
                "size": format_wechat_mteam_size(torrent.get("size")),
                "seeders": torrent.get("seeders", ""),
                "downloader": "qbittorrent",
                "cover": av.get("cover") or av.get("cover_url") or "",
            })
            if qb_accepted:
                self.services.notify("torrent_sent", {
                    "status": qb_status,
                    "title": str(av.get("title") or av_id),
                    "detail": f"{av_id} 已推送到 qBittorrent：{payload['download_message']}",
                    "av_id": av_id,
                    "torrent_id": torrent_id,
                    "torrent_title": torrent_title,
                    "site": "馒头",
                    "size": format_wechat_mteam_size(torrent.get("size")),
                    "seeders": torrent.get("seeders", ""),
                    "downloader": "qbittorrent",
                    "qb_hash": qb_result.get("hash", ""),
                    "cover": av.get("cover") or av.get("cover_url") or "",
                })
            else:
                self.services.notify("task_failed", {
                    "status": qb_status,
                    "title": f"qBittorrent 推送失败：{av_id}",
                    "detail": str(payload["download_message"]),
                    "av_id": av_id,
                    "torrent_id": torrent_id,
                    "torrent_title": torrent_title,
                })
            return {"av_id": av_id, "status": qb_status, "message": payload["download_message"], "torrent": torrent}
        except Exception as exc:
            message = ("标准库推送失败 " + type(exc).__name__) if (single_trial or {}).get("resident") else str(exc)
            if single_trial and single_trial["phase"] == "adding":
                if single_trial.get("resident"):
                    trial.update(single_trial, "confirming", message="核对 qB 回执，不重复推送")
                    return {"av_id": av_id, "status": "pending", "message": message}
                trial.update(single_trial, "held", message="qB 添加结果待核对，不自动重发")
            if save_to_subscription:
                service.update_av_download(av_id, {"download_status": "error", "download_message": message, "mteam_torrent_id": torrent_id, "mteam_torrent_title": torrent_title})
            if post_task:
                self.services.postprocess().update_task(
                    post_task["id"],
                    status="failed",
                    error_code="download_push_failed",
                    error_message=message,
                )
            self.services.log("error", "download", "下载链路失败", {"stage": "download_error", "av_id": av_id, "torrent_id": torrent_id, "error": message})
            self.services.notify("task_failed", {
                "status": "failed",
                "title": f"下载链路失败：{av_id}",
                "detail": message,
                "av_id": av_id,
                "torrent_id": torrent_id,
                "torrent_title": torrent_title,
            })
            return {"av_id": av_id, "status": "error", "message": message, "torrent": torrent}

    def download_wash_from_mteam(self, av: dict[str, Any], mode: str) -> dict[str, Any]:
        av_id = str(av.get("id") or "").strip()
        service = self.services.subscriptions()
        if not av_id:
            return {"av_id": av_id, "status": "error", "message": "缺少番号"}
        settings_data = self.services.system_settings().get()
        if getattr(service, "download_blocked", lambda _: False)(av_id) is True:
            return {"av_id": av_id, "status": "error", "message": "该番号已设为不再下载"}
        wash_settings = service.get_settings().get("wash", {})
        post_task = self.wash_requests.ensure_wash_postprocess_task(av, mode)
        self.services.postprocess().update_task(
            post_task["id"],
            status="mteam_searching",
            data={"mteam_keyword": av_id, "wash_mode": mode},
        )
        filters = wash_filters_for_mode(mode, wash_settings)
        self.services.log("info", "wash", "开始洗版搜索", {
            "stage": "wash_search_start",
            "av_id": av_id,
            "mode": mode,
            "filters": filters,
        })
        mteam_result = self.search_mteam(av_id, settings_data, limit=20)
        torrents_all = mteam_result.get("results") or []
        self.services.log("info", "wash", "MTeam 洗版搜索返回", {
            "stage": "wash_search_result",
            "av_id": av_id,
            "mode": mode,
            "raw_count": len(torrents_all),
            "candidates": summarize_mteam_candidates(torrents_all),
            "message": mteam_result.get("message", ""),
        })
        torrents = filter_mteam_results(torrents_all, filters)
        self.services.log("info", "wash", "洗版过滤完成", {
            "stage": "wash_filter_done",
            "av_id": av_id,
            "mode": mode,
            "matched_count": len(torrents),
            "matched": summarize_mteam_candidates(torrents),
            "filter_audit": mteam_filter_audit(torrents_all, filters),
        })
        self.services.postprocess().add_event(post_task["id"], "info", "wash_filter_done", "洗版 MTeam 搜索和过滤完成", {
            "av_id": av_id,
            "mode": mode,
            "mteam_keyword": av_id,
            "mteam_raw_count": len(torrents_all),
            "mteam_filtered_count": len(torrents),
            "filters": filters,
            "matched": summarize_mteam_candidates(torrents),
            "filter_audit": mteam_filter_audit(torrents_all, filters),
        })
        if not torrents:
            message = str(mteam_result.get("message") or "MTeam 没有匹配洗版资源")
            if torrents_all:
                message = "MTeam 有资源，但不符合洗版条件"
            service.update_av_wash(av_id, {
                "mode": mode,
                "status": "requested",
                "download_status": "waiting",
                "download_message": message,
                "last_checked_at": time.time(),
                "task_id": post_task["id"],
            })
            self.services.postprocess().update_task(
                post_task["id"],
                status="mteam_not_found",
                error_code="mteam_not_found",
                error_message=message,
                data={
                    "mteam_raw_count": len(torrents_all),
                    "mteam_filtered_count": 0,
                    "filter_audit": mteam_filter_audit(torrents_all, filters),
                },
            )
            self.services.log("info", "wash", "洗版本轮未匹配，等待下次轮询", {
                "stage": "wash_wait_next_poll",
                "av_id": av_id,
                "mode": mode,
                "message": message,
                "raw_count": len(torrents_all),
            })
            return {"av_id": av_id, "status": "not_found", "message": message}

        torrent = choose_mteam_torrent(av_id, torrents)
        torrent_id = str(torrent.get("id") or "")
        torrent_title = str(torrent.get("title") or "")
        self.services.postprocess().update_task(
            post_task["id"],
            data={
                "mteam_raw_count": len(torrents_all),
                "mteam_filtered_count": len(torrents),
                "selected_torrent_id": torrent_id,
                "selected_torrent_title": torrent_title,
            },
        )
        if not torrent_id:
            message = "MTeam 结果缺少种子 ID"
            service.update_av_wash(av_id, {
                "mode": mode,
                "status": "error",
                "download_status": "error",
                "download_message": message,
                "mteam_torrent_title": torrent_title,
                "task_id": post_task["id"],
            })
            self.services.postprocess().update_task(
                post_task["id"],
                status="failed",
                error_code="mteam_missing_id",
                error_message=message,
            )
            self.services.log("error", "wash", message, {"stage": "wash_missing_id", "av_id": av_id, "mode": mode, "title": torrent_title})
            return {"av_id": av_id, "status": "error", "message": message, "torrent": torrent}

        self.services.log("info", "wash", "开始下载洗版种子", {
            "stage": "wash_torrent_download_start",
            "av_id": av_id,
            "mode": mode,
            "torrent_id": torrent_id,
            "title": torrent_title,
        })
        try:
            torrent_bytes, filename = download_mteam_torrent(torrent_id, settings_data)
            self.services.log("info", "wash", "开始推送洗版种子到 qBittorrent", {
                "stage": "wash_qb_add_start",
                "av_id": av_id,
                "mode": mode,
                "torrent_id": torrent_id,
                "filename": filename,
            })
            qb_config = self.postprocess_qb_config(settings_data.get("qbittorrent", {}))
            qb_result = self.torrent_client.add_torrent_to_qbittorrent(torrent_bytes, filename, qb_config)
            bind_result = {"status": "skipped"}
            if post_task:
                bind_result = self.bind_qb_to_postprocess_task(post_task, qb_result, qb_config)
            qb_status = str(qb_result.get("status") or "ok")
            if bind_result.get("status") == "reused":
                message = "匹配到的洗版种子已由同番号现有任务使用，等待新的洗版资源"
                saved = service.update_av_wash(av_id, {
                    "mode": mode,
                    "status": "requested",
                    "download_status": "waiting",
                    "download_message": message,
                    "mteam_torrent_id": torrent_id,
                    "mteam_torrent_title": torrent_title,
                    "qb_hash": qb_result.get("hash", ""),
                    "task_id": post_task["id"],
                    "last_checked_at": time.time(),
                })
                self.services.postprocess().update_task(
                    post_task["id"],
                    status="mteam_not_found",
                    error_code="same_av_qb_reused",
                    error_message=message,
                )
                return {
                    "av_id": av_id,
                    "status": "not_found",
                    "message": message,
                    "torrent": torrent,
                    "subscription": saved,
                }
            if bind_result.get("status") == "conflict":
                message = "qB torrent_hash 已绑定到其他后处理任务"
                saved = service.update_av_wash(av_id, {
                    "mode": mode,
                    "status": "error",
                    "download_status": "error",
                    "download_message": message,
                    "mteam_torrent_id": torrent_id,
                    "mteam_torrent_title": torrent_title,
                    "qb_hash": qb_result.get("hash", ""),
                    "task_id": post_task["id"],
                })
                self.services.log("error", "wash", "洗版绑定 qB hash 冲突", {
                    "stage": "wash_qb_hash_conflict",
                    "av_id": av_id,
                    "mode": mode,
                    "torrent_id": torrent_id,
                    "hash": qb_result.get("hash", ""),
                })
                return {"av_id": av_id, "status": "conflict", "message": message, "torrent": torrent, "subscription": saved}
            next_status = "downloading" if qb_status in {"ok", "exists", "sent"} else "error"
            saved = service.update_av_wash(av_id, {
                "mode": mode,
                "status": next_status,
                "download_status": qb_status,
                "download_message": qb_result.get("message", "已发送到 qBittorrent"),
                "mteam_torrent_id": torrent_id,
                "mteam_torrent_title": torrent_title,
                "qb_hash": qb_result.get("hash", ""),
                "task_id": post_task["id"],
            })
            self.services.log("info", "wash", "洗版种子推送完成", {
                "stage": "wash_qb_add_done",
                "av_id": av_id,
                "mode": mode,
                "torrent_id": torrent_id,
                "status": qb_status,
                "message": qb_result.get("message", ""),
                "hash": qb_result.get("hash", ""),
            })
            return {"av_id": av_id, "status": qb_status, "message": qb_result.get("message", ""), "torrent": torrent, "subscription": saved}
        except Exception as exc:
            message = str(exc)
            service.update_av_wash(av_id, {
                "mode": mode,
                "status": "error",
                "download_status": "error",
                "download_message": message,
                "mteam_torrent_id": torrent_id,
                "mteam_torrent_title": torrent_title,
                "task_id": post_task["id"],
            })
            self.services.postprocess().update_task(
                post_task["id"],
                status="failed",
                error_code="qb_push_failed",
                error_message=message,
            )
            self.services.log("error", "wash", "洗版下载链路失败", {
                "stage": "wash_download_error",
                "av_id": av_id,
                "mode": mode,
                "torrent_id": torrent_id,
                "error": message,
            })
            return {"av_id": av_id, "status": "error", "message": message, "torrent": torrent}
