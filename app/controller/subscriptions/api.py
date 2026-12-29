"""Controller HTTP operations for subscriptions, replacements and schedules."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from ..catalog import GLOBAL_MAX_COACTORS, actress_aliases, av_matches_actress, canonical_av_id, normalized_person_name
from ..dependencies import ControllerServices
from ..javdb_service import is_access_ban_error, javdb
from ..postprocessing.repairs import repair_in_progress
from ..subscription_status import subscription_api_record, subscription_is_in_library
from ..worker_results import postprocess_task_is_terminal
from .identities import ActorIdentities
from .metadata import SubscriptionMetadata
from .polling import SubscriptionPolling
from .schedule import SubscriptionSchedule, refresh_status
from .selection import SubscriptionSelection
from .wash import WashRequests
from . import trial, resident, release_policy


@dataclass(frozen=True)
class SubscriptionAPI:
    services: ControllerServices
    actor_identities: ActorIdentities
    cached_actress_profile: Callable[[str], dict[str, Any]]
    cached_subscription_search: Callable[[str, str], list[dict[str, Any]]]
    download_av_from_mteam: Callable[..., dict[str, Any]]
    javdb_source_enabled: Callable[[], bool]
    prepare_subscription_av_payload: Callable[..., dict[str, Any]]
    search_mteam: Callable[..., dict[str, Any]]
    subscribed_avs_with_global_filter: Callable[..., list[dict[str, Any]]]
    subscription_avs_for_actress: Callable[..., list[dict[str, Any]]]
    subscription_polling: SubscriptionPolling
    subscription_schedule: SubscriptionSchedule
    subscription_selection: SubscriptionSelection
    wash_requests: WashRequests
    torrent_client: Any = None

    def _saved_search(self, query: str, search_type: str) -> list[dict[str, Any]]:
        # Keep local matches out of the external cache and scheduled acquisition.
        if search_type == "actress":
            name = normalized_person_name(query)
            rows = [row for row in self.services.subscriptions().get_subscribed_actresses()
                    if name and name in actress_aliases(row)]
            if not rows:
                identity = self.actor_identities.cached_actor_identity(query)
                if identity and identity.get("name"):
                    rows = [identity]
            return [{**row, "id": row.get("id") or row.get("name"),
                     "cover": row.get("cover") or row.get("latest_cover") or ""} for row in rows]
        number = canonical_av_id(query)
        return [row for row in self.subscribed_avs_with_global_filter("subscription_search")
                if number and canonical_av_id(row.get("id")) == number]

    def api_search_subscriptions(self, q: str = "", type: str = "av", include_mteam: bool = False) -> dict[str, object]:
        """搜索番号或女优。"""
        if not q.strip():
            return {"results": [], "type": type}
        try:
            mteam = self.search_mteam(q.strip(), self.services.system_settings().get()) if include_mteam else None
            search_type = "actress" if type == "actress" else "av"
            results = self.cached_subscription_search(q.strip(), search_type)
            if not results:
                results = self._saved_search(q.strip(), search_type)
                if results:
                    return {"results": results, "type": search_type, "mteam": mteam, "local_fallback": True}
            if self.javdb_source_enabled() and not results and is_access_ban_error(javdb.stats().get("last_error")):
                target = "女优" if search_type == "actress" else "番号"
                return {"status": "error", "message": f"JavDB 当前访问被限制，DMM 预售数据源也没有找到该{target}。请暂停抓取或更换代理后再试。", "results": [], "type": search_type, "mteam": mteam}
            return {"results": results, "type": search_type, "mteam": mteam}
        except Exception as e:
            print(f"[API] search error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    async def api_subscribe_av(self, request: Request, background_tasks: BackgroundTasks) -> dict[str, object]:
        """订阅番号"""
        payload = await request.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise HTTPException(status_code=400, detail="番号信息格式不正确")
        payload["id"] = canonical_av_id(payload.get("id"))
        if getattr(self.services.subscriptions(), "download_blocked", lambda _: False)(payload["id"]) is True:
            raise HTTPException(409, "已列入不再下载，请先在媒体库解除")
        trial.guard_active(payload["id"])
        live = payload.pop("single_trial", False) is True
        self.services.log("info", "subscription", "开始订阅番号", {"stage": "subscribe_start", "av_id": payload.get("id")})
        payload = self.prepare_subscription_av_payload(payload, allow_live_detail=False)
        verification = self.subscription_selection.actor_limit_verification(payload, context="manual_subscribe")
        if not verification["ok"]:
            raise HTTPException(status_code=400, detail=verification["reason"] or f"该番号超过全局 {GLOBAL_MAX_COACTORS} 人共演限制，已自动过滤")
        payload = verification["payload"]
        if resident.production() and not live:
            payload.update(download_status="skipped", download_message="仅订阅，未发起下载")
        if not payload.get("download_status"):
            payload["download_status"] = "queued"
        if not payload.get("download_message"):
            payload["download_message"] = "已加入订阅，后台检查 Jellyfin 与 MTeam"
        service = self.services.subscriptions()
        state = trial.reserve(payload["id"], service, services=self.services) if live else None
        result = service.subscribe_av(payload)
        if not result:
            raise HTTPException(409, "该番号已被屏蔽")
        resident.set_enrollment(payload["id"], live)
        download_result = {"status": "queued", "message": "后台检查 Jellyfin 与 MTeam"}
        if state:
            background_tasks.add_task(trial.execute, state,
                                      lambda: self.download_av_from_mteam(result, single_trial=state), self.services)
        elif not resident.production() and not subscription_is_in_library(result):
            background_tasks.add_task(self.subscription_polling.background_download_subscription_av, str(result.get("id") or ""))
        if resident.production() and not live:
            download_result = {"status": "skipped", "message": "仅订阅，未发起下载"}
        self.services.notify("av_subscribed", {
            "status": result.get("status") or "subscribed",
            "title": str(result.get("title") or result.get("id") or ""),
            "detail": f"已订阅 {result.get('id', '')}：{result.get('title') or ''}".strip(),
            "av_id": result.get("id", ""),
            "cover": result.get("cover") or result.get("cover_url") or "",
            "release_date": result.get("date") or result.get("release_date") or "",
        })
        self.services.log("info", "subscription", "订阅番号已写入，后台检查已入队", {"stage": "subscribe_queued", "av_id": result.get("id"), "status": result.get("status"), "download_status": download_result.get("status")})
        return {"status": "ok", "subscription": subscription_api_record(result), "download": download_result}

    def api_unsubscribe_av(self, av_id: str) -> dict[str, object]:
        """取消订阅番号"""
        trial.guard_active(canonical_av_id(av_id))
        service = self.services.subscriptions()
        if not service.unsubscribe_av(av_id):
            raise HTTPException(status_code=404, detail="番号未订阅")
        return {"status": "ok"}

    def api_get_subscribed_av(self) -> dict[str, object]:
        """获取已订阅番号列表"""
        records = [subscription_api_record(item) for item in self.subscribed_avs_with_global_filter("subscription_list")]
        return {
            "subscriptions": records,
            "subscription_preview": resident.enabled() or os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1",
            "single_trial": trial.subscription_view(self.services, records),
        }

    def api_trial_preflight(self, av_id: str) -> dict[str, object]:
        return trial.preflight(canonical_av_id(av_id), self.services)

    def api_standard_download(self, av_id: str, background_tasks: BackgroundTasks) -> dict[str, object]:
        service = self.services.subscriptions()
        av_id = canonical_av_id(av_id)
        state = trial.reserve(av_id, service, existing=True, services=self.services)
        resident.set_enrollment(av_id, True)
        av = next(row for row in service.get_subscribed_av() if row["id"] == av_id)
        background_tasks.add_task(trial.execute, state,
                                  lambda: self.download_av_from_mteam(av, single_trial=state), self.services)
        return {"status": "queued", "av_id": av_id}

    def api_standard_automatic(self, enabled: bool) -> dict[str, object]:
        return resident.set_auto(enabled)

    def api_standard_resume(self, av_id: str, task_id: str = "") -> dict[str, object]:
        return resident.resume(self.services, canonical_av_id(av_id), task_id)

    def api_standard_simulate(self, payload: dict[str, Any]) -> dict[str, object]:
        return release_policy.simulate(self.services,self.search_mteam,payload)

    def api_standard_wash(self, payload: dict[str, Any]) -> dict[str, object]:
        from . import manual_wash
        return manual_wash.request(self.services, self.torrent_client, self.search_mteam, payload)

    def api_standard_policy(self, payload: dict[str, Any]) -> dict[str, object]:
        return release_policy.save(payload)

    def api_recheck_jellyfin(self, av_id: str) -> dict[str, object]:
        """Retry only the library lookup. Never enter acquisition, task reconciliation or notification."""
        service = self.services.subscriptions()
        before = next((dict(item) for item in service.get_subscribed_av() if item["id"] == av_id), None)
        if not before:
            raise HTTPException(404, "番号未订阅")
        if before.get("download_status") != "dedupe_error" or subscription_is_in_library(before):
            return {"status": "skipped"}
        checked = dict(before)
        lookup = self.subscription_polling.subscription_library.apply_jellyfin_status(
            checked, confirmation_source="recheck",
        )
        if lookup["status"] not in ("found", "not_found"):
            raise HTTPException(502, lookup.get("message") or "请先启用 Jellyfin 查重")
        if not service.save_dedupe_recheck(before, checked):
            return {"status": "skipped"}
        return {"status": lookup["status"]}

    def api_download_subscription_av(self, av_id: str) -> dict[str, object]:
        trial.guard_active(canonical_av_id(av_id))
        service = self.services.subscriptions()
        av = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), None)
        if not av:
            raise HTTPException(status_code=404, detail="番号未订阅")
        result = self.download_av_from_mteam(av)
        latest = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), av)
        return {"status": "ok", "result": result, "subscription": subscription_api_record(latest)}

    def api_download_pending_av(self) -> dict[str, object]:
        if resident.production():
            raise HTTPException(409, "请在标准库中开启自动订阅")
        return {"status": "ok", **self.subscription_polling.download_pending_subscriptions()}

    async def api_cleanup_dirty_subscriptions(self, request: Request) -> dict[str, object]:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        dry_run = bool(payload.get("dry_run", True))
        return {"status": "ok", "result": self.subscription_selection.cleanup_dirty_subscriptions(dry_run=dry_run)}

    async def api_update_av_status(self, av_id: str, request: Request) -> dict[str, object]:
        """重新打开订阅；完成状态只允许由 Jellyfin 自动确认。"""
        trial.guard_active(canonical_av_id(av_id))
        payload = await request.json()
        status = payload.get("status", "pending")
        if status != "pending":
            raise HTTPException(status_code=400, detail="完成状态由 Jellyfin 自动确认，不能手动标记")
        service = self.services.subscriptions()
        updated = service.update_av_download(av_id, {
            "status": "pending",
            "library_status": "not_in_library",
            "library_checked_at": 0,
            "library_confirmed_at": 0,
            "library_confirmation_source": "",
            "library_notification_armed": True,
            "library_notification_key": "",
            "library_notified_at": 0,
            "jellyfin_item_id": "",
            "jellyfin_item_name": "",
            "download_status": "queued",
            "download_message": "已重新加入订阅，等待 Jellyfin 与下载检查",
        })
        if not updated:
            raise HTTPException(status_code=404, detail="番号未订阅")
        return {"status": "ok", "subscription": subscription_api_record(updated)}

    async def api_update_av_wash(self, av_id: str, request: Request) -> dict[str, object]:
        if getattr(self.services.subscriptions(), "download_blocked", lambda _: False)(av_id) is True:
            raise HTTPException(409, "该番号已列入不再下载")
        if resident.enabled():
            raise HTTPException(409, "标准库使用智能追新，请在洗版策略中试算。历史媒体保留原状。")
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="洗版信息格式不正确")
        mode = str(payload.get("mode") or "").strip().lower()
        status = str(payload.get("status") or "requested").strip().lower()
        if mode not in {"chinese", "4k"}:
            raise HTTPException(status_code=400, detail="洗版类型必须是 chinese 或 4k")
        if status not in {"requested", "downloading", "completed", "expired", "cancelled", "error"}:
            raise HTTPException(status_code=400, detail="洗版状态不正确")
        service = self.services.subscriptions()
        av = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), None)
        if not av:
            raise HTTPException(status_code=404, detail="番号未订阅")
        if status == "completed":
            raise HTTPException(status_code=400, detail="洗版完成必须由下载、后处理校验和版本激活流程自动判定")
        existing_wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
        existing_task_id = str(existing_wash.get("task_id") or "")
        task = self.wash_requests.ensure_wash_postprocess_task(av, mode) if status == "requested" else (self.services.postprocess().get_task(existing_task_id) if existing_task_id else None)
        if status in {"cancelled", "expired"} and task and not postprocess_task_is_terminal(task) and not repair_in_progress(task):
            task_status = "expired" if status == "expired" else "ignored"
            error_code = "wash_expired" if status == "expired" else "user_cancelled"
            message = "洗版任务超过设置期限，已自动取消" if status == "expired" else "用户取消洗版跟踪"
            stopped = self.wash_requests.stop_task(task, task_status, error_code, message)
            if stopped["status"] == "cancel_pending":
                raise HTTPException(status_code=409, detail="算力端尚未确认停止洗版转码，已保留记录并等待重连")
            self.services.postprocess().add_event(task["id"], "info", "wash_status_cancelled", message, {"av_id": av_id, "status": status})
        wash_payload: dict[str, Any] = {
            "mode": mode,
            "status": status,
            "task_id": task["id"] if task else existing_task_id,
        }
        if status == "requested":
            wash_payload.update({
                "requested_at": time.time(),
                "download_status": "waiting",
                "download_message": "已加入洗版轮询，等待定时任务匹配资源",
                "mteam_torrent_id": "",
                "mteam_torrent_title": "",
                "qb_hash": "",
                "completion_notification_key": "",
                "completion_notified_at": 0,
            })
        elif status in {"cancelled", "expired"}:
            wash_payload.update({
                "download_status": status,
                "download_message": "洗版任务已过期" if status == "expired" else "洗版任务已取消",
            })
        result = service.update_av_wash(av_id, wash_payload)
        if not result:
            raise HTTPException(status_code=404, detail="番号未订阅")
        self.services.log("info", "wash", "洗版状态已更新", {
            "stage": "wash_request_queued",
            "av_id": av_id,
            "mode": mode,
            "status": status,
        })
        download_result = {
            "status": "queued" if status == "requested" else status,
            "message": "已加入洗版轮询，等待定时任务匹配资源" if status == "requested" else str(wash_payload.get("download_message") or ""),
        }
        latest = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), result)
        return {"status": "ok", "subscription": latest, "download": download_result}

    async def api_subscribe_actress(self, request: Request, background_tasks: BackgroundTasks) -> dict[str, object]:
        """订阅女优"""
        payload = await request.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise HTTPException(status_code=400, detail="女优信息格式不正确")
        service = self.services.subscriptions()
        payload = self.subscription_polling.cached_only_enriched_actress_payload(payload)
        result = service.subscribe_actress(payload)
        self.actor_identities.remember_actor_identity(result, match_reason=str(result.get("match_reason") or "subscribed_actor"), confidence=str(result.get("confidence") or "medium"))
        self.services.log("info", "subscription", "订阅女优", {"actress_id": result.get("id"), "name": result.get("name"), "since_date": result.get("since_date")})
        background_tasks.add_task(self.subscription_polling.background_enrich_and_subscribe_latest_actress, str(result.get("id") or ""), future_only=True, download=True)
        latest = {"status": "queued", "message": "后台补全身份并扫描未发售番号", "added": [], "skipped": [], "errors": []}
        self.services.log("info", "subscription", "订阅女优已写入，后台扫描已入队", {
            "stage": "actress_subscribe_queued",
            "actress_id": result.get("id"),
            "name": result.get("name"),
        })
        return {"status": "ok", "subscription": result, "latest": latest}

    async def api_update_actress_subscription(self, actress_id: str, request: Request) -> dict[str, object]:
        """更新女优订阅配置"""
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="女优订阅配置格式不正确")
        service = self.services.subscriptions()
        result = service.update_actress_subscription(actress_id, payload)
        if not result:
            raise HTTPException(status_code=404, detail="女优未订阅")
        return {"status": "ok", "subscription": result}

    def api_subscribe_actress_latest(self, actress_id: str, background_tasks: BackgroundTasks) -> dict[str, object]:
        service = self.services.subscriptions()
        actress = next((item for item in service.get_subscribed_actresses() if item.get("id") == actress_id), None)
        if not actress:
            raise HTTPException(status_code=404, detail="女优未订阅")
        background_tasks.add_task(self.subscription_polling.background_enrich_and_subscribe_latest_actress, actress_id, future_only=True, download=True)
        result = {"status": "queued", "message": "后台扫描未发售番号", "added": [], "skipped": [], "errors": []}
        return {"status": "ok", "result": result}

    def api_unsubscribe_actress(self, actress_id: str) -> dict[str, object]:
        """取消订阅女优"""
        service = self.services.subscriptions()
        if not service.unsubscribe_actress(actress_id):
            raise HTTPException(status_code=404, detail="女优未订阅")
        return {"status": "ok"}

    def api_get_subscribed_actresses(self) -> dict[str, object]:
        """获取已订阅女优列表"""
        service = self.services.subscriptions()
        return {"subscriptions": self.subscription_polling.hydrate_actress_subscriptions_cached(service.get_subscribed_actresses())}

    def api_get_actress_profile(self, actress_id: str) -> dict[str, object]:
        if not actress_id:
            raise HTTPException(status_code=400, detail="actress_id required")
        profile = self.cached_actress_profile(actress_id)
        if not profile:
            profile = {"id": actress_id, "name": "", "cover": ""}
        service = self.services.subscriptions()
        if service.is_actress_subscribed(actress_id) and (profile.get("name") or profile.get("cover")):
            service.update_actress_subscription(actress_id, {
                "name": profile.get("name") or "",
                "cover": profile.get("cover") or "",
            })
        return {"profile": profile}

    def api_get_actress_avs(self, actress_id: str) -> dict[str, object]:
        """获取女优全部作品。"""
        try:
            service = self.services.subscriptions()
            actress = next((item for item in service.get_subscribed_actresses() if item.get("id") == actress_id), None)
            if not actress:
                actress = {"id": actress_id, "name": actress_id}
            results = self.subscription_avs_for_actress(actress, limit=100)
            if not results and actress_aliases(actress):
                results = [av for av in self.subscribed_avs_with_global_filter("actress_saved_works")
                           if av_matches_actress(av, actress)]
                if results:
                    return {"results": results, "local_fallback": True}
            if self.javdb_source_enabled() and not results and is_access_ban_error(javdb.stats().get("last_error")):
                return {"status": "error", "message": "JavDB 当前访问被限制，DMM 预售数据源也没有找到作品。请暂停抓取或更换代理后再试。", "results": []}
            return {"results": results}
        except Exception as e:
            print(f"[API] actress_avs error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    def api_get_subscription_settings(self) -> dict[str, object]:
        service = self.services.subscriptions()
        result = {"settings": service.get_settings()}
        if resident.enabled():
            result["standard_automatic"] = resident.automatic()
        return result

    async def api_update_subscription_settings(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="设置格式不正确")
        service = self.services.subscriptions()
        if resident.enabled() and payload.get("poll_enabled"):
            raise HTTPException(409, "请在订阅页管理标准库自动订阅，避免旧轮询接管历史任务")
        return {"status": "ok", "settings": service.update_settings(payload)}

    def api_poll_subscriptions(self) -> dict[str, object]:
        """手动执行一次女优订阅轮询"""
        return {"status": "ok", "result": self.subscription_schedule.run_subscription_task("actress_poll")}

    def api_get_subscription_tasks(self) -> dict[str, object]:
        return {"tasks": self.subscription_schedule.subscription_tasks_payload()}

    def api_run_subscription_task(self, task_id: str) -> dict[str, object]:
        result = self.subscription_schedule.run_subscription_task(task_id)
        return {"status": refresh_status(task_id, result), "result": result}

    def register_routes(self, app: FastAPI, metadata: SubscriptionMetadata) -> None:
        app.add_api_route("/api/subscriptions/search", self.api_search_subscriptions, methods=["GET"])
        app.add_api_route("/api/subscriptions/av", self.api_subscribe_av, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/{av_id}", self.api_unsubscribe_av, methods=["DELETE"])
        app.add_api_route("/api/subscriptions/av", self.api_get_subscribed_av, methods=["GET"])
        app.add_api_route("/api/subscriptions/av/trial-preflight", self.api_trial_preflight, methods=["GET"])
        if resident.enabled() or os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            if resident.enabled():
                app.add_api_route("/api/subscriptions/standard/policy", release_policy.describe, methods=["GET"])
                app.add_api_route("/api/subscriptions/standard/policy", self.api_standard_policy, methods=["POST"])
                app.add_api_route("/api/subscriptions/standard/simulate", self.api_standard_simulate, methods=["POST"])
                app.add_api_route("/api/subscriptions/standard/wash", self.api_standard_wash, methods=["POST"])
                app.add_api_route("/api/subscriptions/standard/automatic", self.api_standard_automatic, methods=["POST"])
                app.add_api_route("/api/subscriptions/av/{av_id}/standard-resume", self.api_standard_resume, methods=["POST"])
            app.add_api_route("/api/subscriptions/av/{av_id}/standard-download", self.api_standard_download, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/{av_id}/recheck-jellyfin", self.api_recheck_jellyfin, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/{av_id}/download", self.api_download_subscription_av, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/download-pending", self.api_download_pending_av, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/cleanup-dirty", self.api_cleanup_dirty_subscriptions, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/{av_id}/status", self.api_update_av_status, methods=["POST"])
        app.add_api_route("/api/subscriptions/av/{av_id}/wash", self.api_update_av_wash, methods=["POST"])
        app.add_api_route("/api/subscriptions/actor-identities", self.actor_identities.api_list_actor_identities, methods=["GET"])
        app.add_api_route("/api/subscriptions/actor-identities", self.actor_identities.api_save_actor_identity, methods=["POST"])
        app.add_api_route("/api/subscriptions/actor-identities/merge", self.actor_identities.api_merge_actor_identity, methods=["POST"])
        app.add_api_route("/api/subscriptions/actor-identities/delete-alias", self.actor_identities.api_delete_actor_identity_alias, methods=["POST"])
        app.add_api_route("/api/subscriptions/actor-identities/{canonical_id}", self.actor_identities.api_delete_actor_identity, methods=["DELETE"])
        app.add_api_route("/api/subscriptions/actress", self.api_subscribe_actress, methods=["POST"])
        app.add_api_route("/api/subscriptions/actress/{actress_id}", self.api_update_actress_subscription, methods=["POST"])
        app.add_api_route("/api/subscriptions/actress/{actress_id}/subscribe-latest", self.api_subscribe_actress_latest, methods=["POST"])
        app.add_api_route("/api/subscriptions/actress/{actress_id}", self.api_unsubscribe_actress, methods=["DELETE"])
        app.add_api_route("/api/subscriptions/actress", self.api_get_subscribed_actresses, methods=["GET"])
        app.add_api_route("/api/subscriptions/actress/{actress_id}/profile", self.api_get_actress_profile, methods=["GET"])
        app.add_api_route("/api/subscriptions/actress/{actress_id}/avs", self.api_get_actress_avs, methods=["GET"])
        app.add_api_route("/api/subscriptions/av/actresses", metadata.api_get_av_actresses, methods=["GET"])
        app.add_api_route("/api/subscriptions/av/detail", metadata.api_get_av_detail, methods=["GET"])
        app.add_api_route("/api/javdb/listing", metadata.api_get_javdb_listing, methods=["GET"])
        app.add_api_route("/api/dmm/ranking", metadata.api_get_dmm_ranking, methods=["GET"])
        app.add_api_route("/api/javdb/status", metadata.api_get_javdb_status, methods=["GET"])
        app.add_api_route("/api/subscriptions/metadata-cache/status", metadata.api_subscription_metadata_cache_status, methods=["GET"])
        app.add_api_route("/api/subscriptions/asset-cache/status", metadata.api_subscription_asset_cache_status, methods=["GET"])
        app.add_api_route("/api/subscriptions/asset-cache/maintenance", metadata.api_subscription_asset_cache_maintenance, methods=["POST"])
        app.add_api_route("/api/subscriptions/asset-cache/cleanup", metadata.api_subscription_asset_cache_cleanup, methods=["POST"])
        app.add_api_route("/api/subscriptions/settings", self.api_get_subscription_settings, methods=["GET"])
        app.add_api_route("/api/subscriptions/settings", self.api_update_subscription_settings, methods=["POST"])
        app.add_api_route("/api/subscriptions/poll", self.api_poll_subscriptions, methods=["POST"])
        app.add_api_route("/api/subscriptions/tasks", self.api_get_subscription_tasks, methods=["GET"])
        app.add_api_route("/api/subscriptions/tasks/{task_id}/run", self.api_run_subscription_task, methods=["POST"])
