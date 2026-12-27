"""Discover new titles, hydrate subscriptions and process pending downloads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from ..catalog import (
    actor_count_for_limit,
    bad_actress_name,
    canonical_subscription_av_id,
    explain_match,
    is_vr_work,
    normalize_cover_url,
    normalize_image_fields,
)
from ..dependencies import ControllerServices
from ..postprocess_service import automation_since, in_automation_window
from ..subscription_service import date_is_after
from ..subscription_status import subscription_is_in_library
from .acquisition import SubscriptionAcquisition
from .identities import ActorIdentities
from .library import SubscriptionLibrary
from .metadata import SubscriptionMetadata, av_cover_used_as_actress_cover
from .selection import SubscriptionSelection
from .wash import WashRequests


@dataclass(frozen=True)
class SubscriptionPolling:
    services: ControllerServices
    acquisition: SubscriptionAcquisition
    actor_identities: ActorIdentities
    configured_max_coactors: Callable[[], int]
    download_av_from_mteam: Callable[..., dict[str, Any]]
    prepare_subscription_av_payload: Callable[..., dict[str, Any]]
    resolve_av_actors_for_limit: Callable[[dict[str, Any]], list[dict[str, str]]]
    subscribed_avs_with_global_filter: Callable[..., list[dict[str, Any]]]
    subscription_avs_for_actress: Callable[..., list[dict[str, Any]]]
    subscription_library: SubscriptionLibrary
    subscription_metadata: SubscriptionMetadata
    subscription_selection: SubscriptionSelection
    wash_requests: WashRequests

    def poll_subscriptions_once(self) -> dict[str, Any]:
        service = self.services.subscriptions()
        max_coactors = self.configured_max_coactors()
        actresses = [item for item in service.get_subscribed_actresses() if item.get("poll_enabled", True)]
        added: list[dict[str, Any]] = []
        errors: list[str] = []
        self.services.log("info", "subscription", "开始执行订阅轮询", {"actress_count": len(actresses), "max_coactors": max_coactors})
        for actress in actresses:
            actress_id = str(actress.get("id") or "")
            if not actress_id:
                continue
            new_count = 0
            try:
                avs = self.subscription_avs_for_actress(actress, limit=100)
                since_date = str(actress.get("since_date") or "")
                for av in avs:
                    av_id = canonical_subscription_av_id(av)
                    if not date_is_after(str(av.get("date") or ""), since_date):
                        continue
                    if not av_id or service.is_av_subscribed(av_id):
                        continue
                    av = {**av, "id": av_id}
                    if not actress.get("include_vr", False) and is_vr_work(av):
                        self.services.log("info", "subscription", "跳过 VR 女优作品", {"av_id": av_id, "actress_id": actress_id})
                        continue
                    actors = self.resolve_av_actors_for_limit(av)
                    actor_count = actor_count_for_limit(av, actors)
                    if actor_count > max_coactors:
                        self.services.log("info", "subscription", "跳过超过共演人数限制的番号", {"av_id": av_id, "actor_count": actor_count, "max_coactors": max_coactors})
                        continue
                    payload = self.prepare_subscription_av_payload(av)
                    verification = self.subscription_selection.actor_limit_verification(payload, max_coactors=max_coactors, context="actress_poll")
                    if not verification["ok"]:
                        self.services.log("info", "subscription", "详情补全后跳过超过共演人数限制的番号", {"av_id": av_id, "max_coactors": max_coactors, "actor_count": verification["actor_count"]})
                        continue
                    payload = verification["payload"]
                    actors = verification["actors"] or actors
                    payload["auto_subscribed"] = True
                    payload["source_actress_id"] = actress_id
                    payload["source_actress_name"] = actress.get("name", "")
                    payload["actresses"] = [actor.get("name", "") for actor in actors] or [actress.get("name", "")]
                    self.subscription_library.apply_jellyfin_status(payload, arm_library_notification=True, confirmation_source="baseline")
                    saved = service.subscribe_av(payload)
                    if not saved:
                        continue
                    added.append(saved)
                    self.services.log("info", "subscription", "自动订阅新增番号", {
                        "av_id": av_id,
                        "title": saved.get("title", ""),
                        "status": saved.get("status"),
                        "actress": actress.get("name", ""),
                        "cover": saved.get("cover") or saved.get("cover_url") or "",
                        "release_date": av.get("date", ""),
                    })
                    self.services.notify("av_subscribed", {
                        "status": saved.get("status") or "subscribed",
                        "title": str(saved.get("title") or av_id),
                        "detail": f"已订阅 {av_id}：{saved.get('title') or ''}".strip(),
                        "av_id": av_id,
                        "actress": actress.get("name", ""),
                        "release_date": av.get("date", ""),
                        "cover": saved.get("cover") or saved.get("cover_url") or "",
                    })
                    new_count += 1
                service.mark_actress_polled(actress_id, new_count)
            except Exception as exc:
                errors.append(f"{actress.get('name') or actress_id}: {exc}")
                self.services.log("error", "subscription", "女优轮询失败", {"actress_id": actress_id, "error": str(exc)})
                self.services.notify("task_failed", {
                    "status": "failed",
                    "title": "女优订阅轮询失败",
                    "detail": f"{actress.get('name') or actress_id}: {exc}",
                    "actress": actress.get("name", ""),
                })
        service.mark_global_poll()
        self.services.log("info", "subscription", "订阅轮询完成", {"checked": len(actresses), "added": len(added), "errors": len(errors)})
        return {"checked": len(actresses), "added": added, "errors": errors}

    def subscribe_latest_for_actress(self, actress: dict[str, Any], *, future_only: bool = False, download: bool = True) -> dict[str, Any]:
        service = self.services.subscriptions()
        max_coactors = self.configured_max_coactors()
        actress_id = str(actress.get("id") or "")
        since_date = str(actress.get("since_date") or "")
        added: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[str] = []
        if not actress_id:
            return {"added": [], "skipped": [], "errors": ["缺少女优 ID"]}
        self.services.log("info", "subscription", "开始一键订阅女优最新作品", {
            "stage": "actress_subscribe_latest_start",
            "actress_id": actress_id,
            "since_date": since_date,
            "future_only": future_only,
            "download": download,
            "include_vr": bool(actress.get("include_vr", False)),
        })
        try:
            avs = self.subscription_avs_for_actress(actress, limit=100, include_dmm_detail=True)
        except Exception as exc:
            self.services.log("error", "subscription", "读取女优作品失败", {"stage": "actress_subscribe_latest_error", "actress_id": actress_id, "error": str(exc)})
            return {"added": [], "skipped": [], "errors": [str(exc)]}
        self.services.log("info", "subscription", "女优作品读取完成", {
            "stage": "actress_subscribe_latest_avs_loaded",
            "actress_id": actress_id,
            "count": len(avs),
        })

        today = date.today().isoformat()
        for av in avs:
            av_id = canonical_subscription_av_id(av)
            release_date = str(av.get("date") or "")
            if not av_id:
                continue
            av = {**av, "id": av_id}
            if since_date and not date_is_after(release_date, since_date):
                skipped.append({"id": av_id, "reason": "早于限制日期"})
                continue
            if future_only and not date_is_after(release_date, today):
                skipped.append({"id": av_id, "reason": "不是未发售作品"})
                continue
            if not actress.get("include_vr", False) and is_vr_work(av):
                skipped.append({"id": av_id, "reason": "VR 作品未启用订阅"})
                self.services.log("info", "subscription", "跳过 VR 女优作品", {"stage": "actress_vr_skip", "actress_id": actress_id, "av_id": av_id})
                continue
            if service.is_av_subscribed(av_id):
                skipped.append({"id": av_id, "reason": "已订阅"})
                continue
            try:
                actors = self.resolve_av_actors_for_limit(av)
                actor_count = actor_count_for_limit(av, actors)
                if actor_count > max_coactors:
                    skipped.append({"id": av_id, "reason": f"共演人数 {actor_count} 超过限制"})
                    continue
                payload = self.prepare_subscription_av_payload(av)
                verification = self.subscription_selection.actor_limit_verification(payload, max_coactors=max_coactors, context="actress_subscribe_latest")
                if not verification["ok"]:
                    skipped.append({"id": av_id, "reason": verification["reason"] or f"详情补全后共演人数超过 {max_coactors}"})
                    continue
                payload = verification["payload"]
                actors = verification["actors"] or actors
                payload["auto_subscribed"] = True
                payload["source_actress_id"] = actress_id
                payload["source_actress_name"] = actress.get("name", "")
                payload["actresses"] = actors or [{"id": actress_id, "name": actress.get("name", "")}]
                self.subscription_library.apply_jellyfin_status(payload, arm_library_notification=True, confirmation_source="baseline")
                saved = service.subscribe_av(payload)
                if not saved:
                    continue
                added.append(saved)
                self.services.log("info", "subscription", "女优一键订阅新增番号", {
                    "stage": "actress_subscribe_latest_added",
                    "actress_id": actress_id,
                    "actress": actress.get("name", ""),
                    "av_id": av_id,
                    "title": saved.get("title", ""),
                    "cover": saved.get("cover") or saved.get("cover_url") or "",
                    "release_date": release_date,
                    "status": saved.get("status"),
                })
                self.services.notify("av_subscribed", {
                    "status": saved.get("status") or "subscribed",
                    "title": str(saved.get("title") or av_id),
                    "detail": f"已订阅 {av_id}：{saved.get('title') or ''}".strip(),
                    "av_id": av_id,
                    "actress": actress.get("name", ""),
                    "release_date": release_date,
                    "cover": saved.get("cover") or saved.get("cover_url") or "",
                })
                if download and not subscription_is_in_library(saved):
                    self.download_av_from_mteam(saved)
            except Exception as exc:
                errors.append(f"{av_id}: {exc}")
                self.services.notify("task_failed", {
                    "status": "failed",
                    "title": "女优最新作品订阅失败",
                    "detail": f"{av_id}: {exc}",
                    "av_id": av_id,
                    "actress": actress.get("name", ""),
                })
        service.mark_actress_polled(actress_id, len(added))
        self.services.log("info", "subscription", "一键订阅女优最新作品完成", {
            "stage": "actress_subscribe_latest_done",
            "actress_id": actress_id,
            "added": len(added),
            "skipped": len(skipped),
            "errors": len(errors),
        })
        return {"added": added, "skipped": skipped, "errors": errors}

    def refresh_library_status_for_subscriptions(self, limit: int = 80) -> int:
        changed = 0
        items = [item for item in self.subscribed_avs_with_global_filter("library_refresh") if not subscription_is_in_library(item)][:limit]
        for item in items:
            updated = self.subscription_library.refresh_subscription_library_status(item, include_existing=False, transition_source="poll")
            if subscription_is_in_library(updated) and not subscription_is_in_library(item):
                changed += 1
        if changed:
            self.services.log("info", "jellyfin", "刷新订阅入库状态完成", {"stage": "jellyfin_refresh_done", "changed": changed})
        return changed

    def reconcile_local_subscription_states(self, limit: int = 500) -> int:
        changed = 0
        items = [
            item for item in self.services.subscriptions().get_subscribed_av()
            if not subscription_is_in_library(item)
        ][:limit]
        for item in items:
            before = (
                str(item.get("status") or ""),
                str(item.get("download_status") or ""),
                str(item.get("download_message") or ""),
            )
            updated, handled = self.subscription_library.reconcile_subscription_existing_media(item)
            after = (
                str(updated.get("status") or ""),
                str(updated.get("download_status") or ""),
                str(updated.get("download_message") or ""),
            )
            if handled and after != before:
                changed += 1
        return changed

    def download_pending_subscriptions(self) -> dict[str, Any]:
        since = automation_since(self.services.postprocess().get_settings())
        items = [
            item for item in self.subscribed_avs_with_global_filter("bulk_download")
            if in_automation_window(item.get("subscribed_at"), since) and not subscription_is_in_library(item)
        ]
        priority = {
            "error": 0,
            "dedupe_error": 1,
            "not_found": 2,
            "": 3,
            "queued": 4,
            "searching": 5,
            "downloading": 6,
            "downloaded": 7,
            "waiting_worker": 8,
            "processing": 9,
        }
        items.sort(key=lambda item: (priority.get(str(item.get("download_status") or ""), 5), float(item.get("subscribed_at") or 0)))
        self.services.log("info", "download", "开始一键下载订阅中番号", {"stage": "bulk_download_start", "count": len(items)})
        results: list[dict[str, Any]] = []
        for index, item in enumerate(items, start=1):
            av_id = str(item.get("id") or "")
            try:
                result = self.download_av_from_mteam(item)
            except Exception as exc:
                message = str(exc)
                self.services.subscriptions().update_av_download(av_id, {"download_status": "error", "download_message": message})
                self.services.log("error", "download", "批量订阅下载单项异常，继续处理后续番号", {
                    "stage": "bulk_download_item_error",
                    "av_id": av_id,
                    "index": index,
                    "count": len(items),
                    "error": message,
                })
                result = {"av_id": av_id, "status": "error", "message": message}
            results.append(result)
            self.services.log("info", "download", "批量订阅下载进度", {
                "stage": "bulk_download_progress",
                "av_id": av_id,
                "index": index,
                "count": len(items),
                "status": result.get("status", ""),
            })
        sent = len([item for item in results if item.get("status") in {"ok", "exists", "sent"}])
        not_found = len([item for item in results if item.get("status") == "not_found"])
        failed = len([item for item in results if item.get("status") in {"error", "failed", "conflict", "dedupe_error", "existing_failed"}])
        active = len([item for item in results if item.get("status") == "active"])
        self.services.log("info", "download", "一键下载完成", {
            "stage": "bulk_download_done",
            "count": len(results),
            "sent": sent,
            "not_found": not_found,
            "failed": failed,
            "active": active,
        })
        return {"results": results, "checked": len(items), "sent": sent, "not_found": not_found, "failed": failed, "active": active}

    def download_pending_wash_subscriptions(self) -> dict[str, Any]:
        service = self.services.subscriptions()
        since = automation_since(self.services.postprocess().get_settings())
        expired = self.wash_requests.expire_wash_requests_with_postprocess()
        items = [
            item for item in self.subscribed_avs_with_global_filter("wash_bulk_download")
            if isinstance(item.get("wash"), dict)
            and in_automation_window(item["wash"].get("requested_at"), since)
            and item.get("wash", {}).get("mode") in {"chinese", "4k"}
            and item.get("wash", {}).get("status") in {"requested", "error"}
        ]
        self.services.log("info", "wash", "开始洗版轮询", {
            "stage": "wash_bulk_start",
            "count": len(items),
            "expired": expired,
        })
        results = [self.acquisition.download_wash_from_mteam(item, str(item.get("wash", {}).get("mode") or "")) for item in items]
        sent = len([item for item in results if item.get("status") in {"ok", "exists", "sent"}])
        not_found = len([item for item in results if item.get("status") == "not_found"])
        errors = len([item for item in results if item.get("status") == "error"])
        self.services.log("info", "wash", "洗版轮询完成", {
            "stage": "wash_bulk_done",
            "count": len(results),
            "sent": sent,
            "not_found": not_found,
            "errors": errors,
            "expired": expired,
        })
        return {
            "results": results,
            "checked": len(items),
            "sent": sent,
            "not_found": not_found,
            "errors": errors,
            "expired": expired,
        }

    def run_subscription_background_job(self, name: str, worker: Callable[[], Any]) -> None:
        try:
            self.services.log("info", "subscription", "后台订阅任务开始", {"stage": "subscription_background_start", "job": name})
            worker()
            self.services.log("info", "subscription", "后台订阅任务完成", {"stage": "subscription_background_done", "job": name})
        except Exception as exc:
            self.services.log("error", "subscription", "后台订阅任务失败", {
                "stage": "subscription_background_error",
                "job": name,
                "error": str(exc),
            })

    def background_download_subscription_av(self, av_id: str) -> None:
        service = self.services.subscriptions()
        av = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), None)
        if not av:
            return
        self.run_subscription_background_job(f"download_av:{av_id}", lambda: self.download_av_from_mteam(av))

    def cached_only_enriched_actress_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = normalize_image_fields(payload)
        if av_cover_used_as_actress_cover(result.get("cover")):
            result.setdefault("latest_cover", result.get("cover"))
            result["cover"] = ""
        actress_ref = str(result.get("id") or result.get("name") or "").strip()
        actress_name = str(result.get("name") or actress_ref).strip()
        identity = self.actor_identities.cached_actor_identity(actress_name or actress_ref)
        if identity:
            for field in ("javdb_id", "dmm_name", "dmm_url", "source", "source_chain", "match_reason", "confidence", "javlibrary_star_id"):
                if identity.get(field) and not result.get(field):
                    result[field] = identity.get(field)
            if not result.get("cover") and identity.get("cover"):
                result["cover"] = normalize_cover_url(str(identity.get("cover") or ""))
            if not result.get("latest_cover") and identity.get("latest_cover"):
                result["latest_cover"] = normalize_cover_url(str(identity.get("latest_cover") or ""))
            for field in ("latest_av_id", "latest_title", "latest_date"):
                if identity.get(field) and not result.get(field):
                    result[field] = identity.get(field)
            if bad_actress_name(result.get("name")) and identity.get("name"):
                result["name"] = identity.get("name")
        if not result.get("dmm_name") and not bad_actress_name(result.get("name")):
            result["dmm_name"] = result.get("name")
        return explain_match(normalize_image_fields(result), default_reason="actor_identity_cache", default_confidence="medium")

    def hydrate_actress_subscriptions_cached(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        service = self.services.subscriptions()
        hydrated: list[dict[str, Any]] = []
        for item in items:
            current = normalize_image_fields(dict(item or {}))
            needs_name = bad_actress_name(current.get("name"))
            bad_cover = av_cover_used_as_actress_cover(current.get("cover"))
            needs_cover = not current.get("cover") or bad_cover
            if needs_name or needs_cover or not current.get("javlibrary_star_id"):
                cached = self.cached_only_enriched_actress_payload(current)
                patch: dict[str, Any] = {}
                for field in ("name", "cover", "latest_cover", "latest_av_id", "latest_title", "latest_date", "source", "source_chain", "match_reason", "confidence", "javdb_id", "dmm_name", "dmm_url", "javlibrary_star_id"):
                    value = cached.get(field)
                    if value and not current.get(field):
                        patch[field] = value
                if bad_cover:
                    patch["cover"] = cached.get("cover") or ""
                if patch:
                    updated = service.update_actress_subscription(str(current.get("id") or ""), patch)
                    current = updated or {**current, **patch}
            hydrated.append(normalize_image_fields(current))
        return hydrated

    def background_enrich_and_subscribe_latest_actress(self, actress_id: str, *, future_only: bool = True, download: bool = True) -> None:
        def worker() -> None:
            service = self.services.subscriptions()
            actress = next((item for item in service.get_subscribed_actresses() if item.get("id") == actress_id), None)
            if not actress:
                return
            enriched = self.subscription_metadata.enriched_actress_payload(dict(actress))
            if enriched:
                updated = service.subscribe_actress({**actress, **enriched})
                self.actor_identities.remember_actor_identity(updated, match_reason=str(updated.get("match_reason") or "subscribed_actor"), confidence=str(updated.get("confidence") or "medium"))
                self.subscribe_latest_for_actress(updated, future_only=future_only, download=download)
            else:
                self.subscribe_latest_for_actress(actress, future_only=future_only, download=download)

        self.run_subscription_background_job(f"actress_latest:{actress_id}", worker)
