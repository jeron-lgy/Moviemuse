"""Video summary hydration, detail retrieval and actor limits."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any

from ..assets import allowed_external_url
from ..catalog import GLOBAL_MAX_COACTORS, canonical_av_id, normalize_actor_items, normalize_image_fields
from ..dependencies import ControllerServices
from ..dmm_service import dmm
from ..javdb_service import javdb
from ..subscriptions.identities import METADATA_DETAIL_TTL
from ..subscriptions.metadata import DMM_HOSTS, JAVDB_HOSTS
from .assets import MetadataAssets
from .cache import MetadataCache, metadata_cache_key


def detail_cache_keys(payload: dict[str, Any] | str) -> list[str]:
    if isinstance(payload, dict):
        av_id = canonical_av_id(payload.get("id"))
        url = str(payload.get("url") or "").strip()
    else:
        av_id = ""
        url = str(payload or "").strip()
    keys: list[str] = []
    if av_id:
        keys.append(f"id:{av_id}")
    if url:
        keys.append(f"url:{hashlib.sha256(url.encode('utf-8')).hexdigest()}")
    return keys


def detail_has_actors(detail: dict[str, Any]) -> bool:
    actors = detail.get("actors") or detail.get("actresses")
    if actors:
        return True
    nested = detail.get("detail") if isinstance(detail.get("detail"), dict) else {}
    return bool(nested.get("actors") or nested.get("actresses"))


def detail_needs_refresh(detail: dict[str, Any], target_url: str) -> bool:
    if not detail:
        return False
    if not allowed_external_url(target_url, DMM_HOSTS):
        return False
    actors = detail.get("actresses") or detail.get("actors") or []
    if not actors and isinstance(detail.get("detail"), dict):
        actors = detail["detail"].get("actresses") or detail["detail"].get("actors") or []
    has_dmm_actor_url = any(isinstance(actor, dict) and str(actor.get("url") or "").strip() for actor in (actors if isinstance(actors, list) else []))
    return not detail_has_actors(detail) or not has_dmm_actor_url


@dataclass
class MetadataDetails:
    services: ControllerServices
    metadata_assets: MetadataAssets
    metadata_cache: MetadataCache

    def configured_max_coactors(self) -> int:
        try:
            value = int(self.services.subscriptions().get_settings().get("max_coactors") or GLOBAL_MAX_COACTORS)
        except (TypeError, ValueError):
            value = GLOBAL_MAX_COACTORS
        return max(1, min(GLOBAL_MAX_COACTORS, value))

    def javdb_source_enabled(self) -> bool:
        env_value = os.getenv("SUBSCRIPTION_JAVDB_SOURCE_ENABLED")
        if env_value is not None:
            return env_value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(self.services.subscriptions().get_settings().get("javdb_source_enabled", False))

    def resolve_av_actors_for_limit(self, av: dict[str, Any]) -> list[dict[str, str]]:
        detail = self.cached_av_detail(av)
        if isinstance(detail, dict):
            actors = normalize_actor_items(detail.get("actors") or detail.get("actresses") or detail.get("actress"))
            if actors:
                return actors
            nested = detail.get("detail") if isinstance(detail.get("detail"), dict) else {}
            actors = normalize_actor_items(nested.get("actors") or nested.get("actresses") or nested.get("actress"))
            if actors:
                return actors
        detail_actors = []
        if self.javdb_source_enabled() and av.get("url") and allowed_external_url(str(av.get("url") or ""), JAVDB_HOSTS):
            detail_actors = javdb.get_av_actresses(str(av.get("url") or ""), include_profiles=False)
        return normalize_actor_items(detail_actors) or normalize_actor_items(av.get("actresses") or av.get("actress"))

    def remember_av_summaries(self, items: list[dict[str, Any]]) -> None:
        remembered: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, dict):
                remembered.append(self.metadata_assets.remember_av_metadata(item))
        self.metadata_assets.schedule_cover_asset_prewarm(remembered)

    def hydrate_av_with_cached_summary(self, item: dict[str, Any]) -> dict[str, Any]:
        av_id = canonical_av_id(item.get("id"))
        if not av_id:
            return normalize_image_fields(item)
        cached = self.metadata_cache.cached_av_summary(av_id)
        if not cached:
            return normalize_image_fields(item)
        result = dict(item)
        for field in ("date", "release_date", "duration", "rating", "maker", "label", "director", "source", "source_chain", "source_scope", "match_reason", "confidence"):
            if not result.get(field) and cached.get(field):
                result[field] = cached.get(field)
        if not result.get("title") or result.get("title") == "Product":
            result["title"] = cached.get("title") or result.get("title")
        if not result.get("cover") and cached.get("cover"):
            result["cover"] = cached.get("cover")
        if not result.get("actresses") and cached.get("actresses"):
            result["actresses"] = cached.get("actresses")
        if cached.get("cover_proxy"):
            result["cover_proxy"] = cached.get("cover_proxy")
        return normalize_image_fields(result)

    def cached_av_detail(self, payload: dict[str, Any] | str) -> dict[str, Any]:
        for key in detail_cache_keys(payload):
            cached = self.metadata_cache.cache_get("av_detail", key)
            if isinstance(cached, dict):
                return cached
        return {}

    def store_av_detail(self, payload: dict[str, Any] | str, detail: dict[str, Any]) -> None:
        if not detail:
            return
        for key in detail_cache_keys(payload):
            self.metadata_cache.cache_set("av_detail", key, detail, METADATA_DETAIL_TTL)
        av_id = canonical_av_id(detail.get("id") or (payload.get("id") if isinstance(payload, dict) else ""))
        if av_id:
            normalized_detail = {**detail, "id": av_id}
            self.metadata_cache.cache_set("av_detail", f"id:{av_id}", normalized_detail, METADATA_DETAIL_TTL)
            self.metadata_assets.remember_av_metadata(normalized_detail)

    def cached_detail_for_url(self, url: str) -> dict[str, Any]:
        target_url = str(url or "").strip()
        if not target_url:
            return {}
        cached = self.cached_av_detail(target_url)
        if cached and not detail_needs_refresh(cached, target_url):
            self.services.log("info", "metadata-cache", "番号详情命中 SQLite 缓存", {"stage": "av_detail_sqlite_cache_hit", "url": target_url})
            return cached
        if cached:
            self.services.log("info", "metadata-cache", "DMM 详情缓存缺少女优字段，刷新详情", {"stage": "dmm_detail_cache_refresh", "url": target_url})

        summary = {}
        for item in self.metadata_cache.cache_get("subscription_search", metadata_cache_key("av", target_url), allow_stale=True) or []:
            if isinstance(item, dict) and str(item.get("url") or "").strip() == target_url:
                summary = item
                break

        def fetch() -> dict[str, Any]:
            if allowed_external_url(target_url, DMM_HOSTS):
                return dmm.get_av_detail(summary or target_url)
            if allowed_external_url(target_url, JAVDB_HOSTS) and not self.javdb_source_enabled():
                return {}
            return javdb.get_av_detail(target_url)

        detail = fetch()
        if isinstance(detail, dict) and detail:
            self.store_av_detail({"url": target_url, **summary}, detail)
            return detail
        stale = self.metadata_cache.cache_get("av_detail", detail_cache_keys(target_url)[0], allow_stale=True) if detail_cache_keys(target_url) else None
        return stale if isinstance(stale, dict) else {}
