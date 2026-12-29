"""Subscription display data, metadata lookup and asset cache endpoints."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from ...shared.metrics import runtime_memory_summary
from ..assets import allowed_external_url
from ..catalog import bad_actress_name, explain_match, normalize_cover_url, normalize_image_fields
from ..dependencies import ControllerServices
from ..dmm_service import dmm
from ..javdb_service import javdb
from ..javlibrary_service import javlibrary
from .identities import ActorIdentities


JAVDB_HOSTS = ("javdb.com",)
DMM_HOSTS = ("dmm.co.jp",)
JAVLIBRARY_HOSTS = ("javlibrary.com",)


def av_cover_used_as_actress_cover(value: object) -> bool:
    url = str(value or "").strip()
    if not url:
        return False
    parsed = urlparse(url)
    path = parsed.path.lower()
    host = parsed.netloc.lower()
    return "dmm.co.jp" in host and "/mono/movie/adult/" in path


@dataclass(frozen=True)
class SubscriptionMetadata:
    services: ControllerServices
    actor_identities: ActorIdentities
    cached_actress_identity: Callable[[str], dict[str, Any]]
    cached_actress_profile: Callable[[str], dict[str, Any]]
    cached_detail_for_url: Callable[[str], dict[str, Any]]
    cached_dmm_ranking: Callable[..., dict[str, Any]]
    cached_listing: Callable[..., list[dict[str, Any]]]
    freeze_released_asset_cache: Callable[[], dict[str, Any]]
    javdb_source_enabled: Callable[[], bool]
    maintain_asset_cache: Callable[..., dict[str, Any]]
    subscription_avs_for_actress: Callable[..., list[dict[str, Any]]]

    def latest_actress_work_summary(self, actress: dict[str, Any] | str) -> dict[str, str]:
        payload = {"id": actress, "name": actress} if isinstance(actress, str) else dict(actress)
        try:
            works = self.subscription_avs_for_actress(payload, limit=20)
        except Exception as exc:
            self.services.log("warning", "subscription", "女优作品封面兜底失败", {"actress_id": payload.get("id", ""), "error": str(exc)})
            return {}
        for item in works:
            cover = normalize_cover_url(str(item.get("cover") or "").strip())
            if cover:
                return {
                    "latest_cover": cover,
                    "latest_av_id": str(item.get("id") or ""),
                    "latest_title": str(item.get("title") or ""),
                    "latest_date": str(item.get("date") or item.get("release_date") or ""),
                }
        return {}

    def first_actress_work_cover(self, actress_id: str) -> str:
        return self.latest_actress_work_summary(actress_id).get("latest_cover", "")

    def enriched_actress_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = normalize_image_fields(payload)
        if av_cover_used_as_actress_cover(result.get("cover")):
            result.setdefault("latest_cover", result.get("cover"))
            result["cover"] = ""
        actress_ref = str(result.get("id") or result.get("name") or "").strip()
        if not actress_ref:
            return result
        actress_name = str(result.get("name") or actress_ref).strip()
        identity: dict[str, Any] = {}
        try:
            identity = self.cached_actress_identity(actress_name or actress_ref)
        except Exception as exc:
            self.services.log("warning", "subscription", "女优双源身份补全失败", {"actress_id": actress_ref, "name": actress_name, "error": str(exc)})

        if identity:
            if identity.get("javdb_id"):
                result["javdb_id"] = identity.get("javdb_id")
            elif identity.get("source") == "javdb" and identity.get("id"):
                result["javdb_id"] = identity.get("id")
            if identity.get("dmm_name"):
                result["dmm_name"] = identity.get("dmm_name")
            elif identity.get("name"):
                result["dmm_name"] = identity.get("name")
            if identity.get("dmm_url"):
                result["dmm_url"] = identity.get("dmm_url")
            if identity.get("source"):
                result["source"] = identity.get("source")
            if identity.get("source_chain"):
                result["source_chain"] = identity.get("source_chain")
            if identity.get("match_reason"):
                result.setdefault("match_reason", identity.get("match_reason"))
            if identity.get("confidence"):
                result.setdefault("confidence", identity.get("confidence"))
            if identity.get("javlibrary_star_id"):
                result["javlibrary_star_id"] = identity.get("javlibrary_star_id")
            if not result.get("cover") and identity.get("source") != "dmm" and identity.get("cover"):
                result["cover"] = normalize_cover_url(str(identity.get("cover") or ""))
            if bad_actress_name(result.get("name")) and identity.get("name"):
                result["name"] = identity.get("name")

        profile: dict[str, Any] = {}
        try:
            profile_ref = str(result.get("javdb_id") or actress_ref)
            profile = self.cached_actress_profile(profile_ref) or {}
        except Exception as exc:
            self.services.log("warning", "subscription", "女优资料补全失败", {"actress_id": actress_ref, "error": str(exc)})

        profile_id = str(profile.get("id") or "").strip()
        profile_name = str(profile.get("name") or "").strip()
        profile_cover = normalize_cover_url(str(profile.get("cover") or "").strip())

        if profile_id and profile_id != actress_ref and re.fullmatch(r"[A-Za-z0-9]+", profile_id):
            result["id"] = profile_id
            result["javdb_id"] = profile_id
        if profile_name and bad_actress_name(result.get("name")) and not bad_actress_name(profile_name):
            result["name"] = profile_name
        elif bad_actress_name(result.get("name")):
            result["name"] = actress_ref

        if not result.get("cover") and profile_cover:
            result["cover"] = profile_cover
        if not result.get("cover") and not result.get("latest_cover"):
            result.update(self.latest_actress_work_summary(result))
        if not result.get("dmm_name") and not bad_actress_name(result.get("name")):
            result["dmm_name"] = result.get("name")
        if not result.get("dmm_url") and str(result.get("url") or "").strip() and allowed_external_url(str(result.get("url") or ""), DMM_HOSTS):
            result["dmm_url"] = str(result.get("url") or "").strip()
        result = explain_match(normalize_image_fields(result), default_reason="actor_identity_enriched", default_confidence="medium")
        self.actor_identities.remember_actor_identity(result, match_reason=str(result.get("match_reason") or ""), confidence=str(result.get("confidence") or ""))
        return result

    def hydrate_actress_subscriptions(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        service = self.services.subscriptions()
        hydrated: list[dict[str, Any]] = []
        for item in items:
            current = dict(item)
            needs_name = bad_actress_name(current.get("name"))
            bad_cover = av_cover_used_as_actress_cover(current.get("cover"))
            needs_cover = not current.get("cover") or bad_cover
            enriched = self.enriched_actress_payload(current)
            enriched_id = str(enriched.get("id") or "").strip()
            current_id = str(current.get("id") or "").strip()
            if enriched_id and enriched_id != current_id:
                current = service.subscribe_actress({**current, **enriched})
                needs_name = False
                needs_cover = False
            if needs_name or needs_cover:
                patch: dict[str, Any] = {}
                if needs_name and not bad_actress_name(enriched.get("name")):
                    patch["name"] = enriched.get("name")
                if needs_cover and (bad_cover or enriched.get("cover") or enriched.get("latest_cover")):
                    patch["cover"] = enriched.get("cover") or ""
                    patch["latest_cover"] = enriched.get("latest_cover") or ""
                    patch["latest_av_id"] = enriched.get("latest_av_id") or ""
                    patch["latest_title"] = enriched.get("latest_title") or ""
                    patch["latest_date"] = enriched.get("latest_date") or ""
                if patch:
                    updated = service.update_actress_subscription(str(current.get("id") or ""), patch)
                    current = updated or {**current, **patch}
            hydrated.append(current)
        return hydrated

    def api_get_av_actresses(self, url: str = "", profiles: bool = True) -> dict[str, object]:
        """从番号详情页获取女优列表"""
        if not url:
            raise HTTPException(status_code=400, detail="url 参数不能为空")
        if not (allowed_external_url(url, JAVDB_HOSTS) or allowed_external_url(url, DMM_HOSTS)):
            raise HTTPException(status_code=403, detail="只允许访问 javdb 或 DMM 详情页")
        try:
            if allowed_external_url(url, DMM_HOSTS):
                actresses = self.cached_detail_for_url(url).get("actresses") or []
            else:
                detail = self.cached_detail_for_url(url)
                actresses = detail.get("actors") or detail.get("actresses") or []
                if not actresses and self.javdb_source_enabled():
                    actresses = javdb.get_av_actresses(url, include_profiles=profiles)
            return {"actresses": actresses}
        except Exception as e:
            print(f"[API] get_av_actresses error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    def api_get_av_detail(self, url: str = "") -> dict[str, object]:
        if not url:
            raise HTTPException(status_code=400, detail="url 参数不能为空")
        if not (allowed_external_url(url, JAVDB_HOSTS) or allowed_external_url(url, DMM_HOSTS)):
            raise HTTPException(status_code=403, detail="只允许访问 javdb 或 DMM 详情页")
        try:
            return {"detail": self.cached_detail_for_url(url)}
        except Exception as e:
            print(f"[API] get_av_detail error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    def api_get_javdb_listing(self, url: str = "", force: bool = False, limit: int = 16, name: str = "",
                              prefer_cache: bool = False) -> dict[str, object]:
        if not url:
            raise HTTPException(status_code=400, detail="url 参数不能为空")
        if not (allowed_external_url(url, JAVDB_HOSTS) or allowed_external_url(url, DMM_HOSTS)):
            raise HTTPException(status_code=403, detail="只允许访问 javdb 或 DMM 页面")
        try:
            safe_limit = max(1, min(60, int(limit or 16)))
            info = {}
            rows = self.cached_listing(url, limit=safe_limit, force_refresh=force, maker_name=name,
                                       prefer_cache=prefer_cache, info=info)
            return {"results": rows, "cache": info}
        except Exception as e:
            print(f"[API] get_javdb_listing error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    def api_get_dmm_ranking(self, kind: str = "movie", term: str = "daily", force: bool = False,
                            limit: int = 100, prefer_cache: bool = False) -> dict[str, object]:
        try:
            safe_limit = max(1, min(100, int(limit or 100)))
            ranking = self.cached_dmm_ranking(kind, term, safe_limit, force_refresh=force, prefer_cache=prefer_cache)
            return {"status": "ok", "ranking": ranking}
        except Exception as e:
            print(f"[API] get_dmm_ranking error: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    def api_get_javdb_status(self) -> dict[str, object]:
        return {
            "status": "ok",
            "javdb": javdb.stats(),
            "javdb_source_enabled": self.javdb_source_enabled(),
            "dmm": dmm.stats(),
            "javlibrary": javlibrary.stats(),
            "metadata_cache": self.services.subscriptions().metadata_cache_stats(),
            "asset_cache": self.services.subscriptions().asset_cache_stats(),
            "runtime_memory": runtime_memory_summary(),
        }

    def api_subscription_metadata_cache_status(self, clean: bool = True) -> dict[str, object]:
        service = self.services.subscriptions()
        deleted = service.delete_expired_metadata_cache() if clean else 0
        return {
            "status": "ok",
            "deleted_expired": deleted,
            "metadata_cache": service.metadata_cache_stats(),
            "asset_cache": service.asset_cache_stats(),
            "javdb": javdb.stats(),
            "javdb_source_enabled": self.javdb_source_enabled(),
            "dmm": dmm.stats(),
            "javlibrary": javlibrary.stats(),
        }

    def api_subscription_asset_cache_status(self) -> dict[str, object]:
        settings_payload = self.services.subscriptions().get_settings()
        return {
            "status": "ok",
            "asset_cache": self.services.subscriptions().asset_cache_stats(),
            "max_mb": settings_payload.get("asset_cache_max_mb", 2048),
        }

    async def api_subscription_asset_cache_maintenance(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        max_mb = payload.get("max_mb") if isinstance(payload, dict) else None
        max_bytes = None
        if max_mb not in (None, ""):
            max_bytes = max(0, int(float(max_mb) * 1024 * 1024))
        return {"status": "ok", "result": self.maintain_asset_cache(max_bytes)}

    async def api_subscription_asset_cache_cleanup(self, request: Request) -> dict[str, object]:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        freeze = bool(payload.get("freeze", True))
        max_mb = payload.get("max_mb", 0)
        max_bytes = max(0, int(float(max_mb or 0) * 1024 * 1024))
        freeze_result = self.freeze_released_asset_cache() if freeze else {"checked": 0, "frozen": 0}
        cleanup_result = self.services.subscriptions().cleanup_asset_cache(max_bytes)
        stats = self.services.subscriptions().asset_cache_stats()
        return {
            "status": "ok",
            "result": {
                "freeze": freeze_result,
                "cleanup": cleanup_result,
                "asset_cache": stats,
                "max_bytes": max_bytes,
            },
        }
