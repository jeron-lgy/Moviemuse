"""DMM ranking retrieval, cache and public presentation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from ..catalog import append_source_chain, canonical_av_id, explain_match, normalize_image_fields
from ..dependencies import ControllerServices
from ..dmm_service import dmm, ranking_has_missing_pages
from .assets import MetadataAssets, public_metadata_item
from .cache import MetadataCache, metadata_cache_key
from .details import MetadataDetails
from .sources import METADATA_DMM_RANKING_TTL


def normalize_dmm_ranking_kind(value: object) -> str:
    return "actress" if str(value or "").strip().lower() == "actress" else "movie"


def normalize_dmm_ranking_term(kind: str, value: object) -> str:
    if kind == "actress":
        return "monthly"
    term = str(value or "").strip().lower()
    aliases = {
        "day": "daily",
        "daily": "daily",
        "week": "week",
        "weekly": "week",
        "month": "monthly",
        "monthly": "monthly",
    }
    return aliases.get(term, "daily")


@dataclass
class DmmRankings:
    filter_avs_by_actor_limit: Callable[..., list[dict[str, Any]]]
    metadata_assets: MetadataAssets
    metadata_cache: MetadataCache
    services: ControllerServices
    details: MetadataDetails

    def public_dmm_ranking(self, payload: dict[str, Any], *, cached: bool = False) -> dict[str, Any]:
        kind = normalize_dmm_ranking_kind(payload.get("kind"))
        term = normalize_dmm_ranking_term(kind, payload.get("term"))
        raw_items = payload.get("items") if isinstance(payload.get("items"), list) else []
        items: list[dict[str, Any]] = []
        if kind == "actress":
            for item in raw_items:
                if not isinstance(item, dict) or not (item.get("name") or item.get("id")):
                    continue
                row = normalize_image_fields({key: value for key, value in item.items() if not str(key).startswith("_")})
                row["source"] = str(row.get("source") or "dmm")
                row["source_scope"] = str(row.get("source_scope") or "ranking")
                row = explain_match(row, default_reason="dmm_actress_ranking", default_confidence="medium")
                items.append(row)
        else:
            rows = [
                self.metadata_assets.annotate_unavailable_cover(public_metadata_item(explain_match(append_source_chain(item, "dmm"), default_reason="dmm_ranking", default_confidence="medium")))
                for item in raw_items
                if isinstance(item, dict) and canonical_av_id(item.get("id")) and re.fullmatch(r"[A-Z]{2,10}-\d{2,5}", canonical_av_id(item.get("id")))
            ]
            items = self.filter_avs_by_actor_limit(rows, context="dmm_ranking")
        return {
            "kind": kind,
            "term": term,
            "source": "dmm",
            "cached": cached,
            "fetched_at": payload.get("fetched_at", 0),
            "items": items,
        }

    def cached_dmm_ranking(self, kind: str = "movie", term: str = "daily", limit: int = 100, *,
                           force_refresh: bool = False, prefer_cache: bool = False) -> dict[str, Any]:
        safe_kind = normalize_dmm_ranking_kind(kind)
        safe_term = normalize_dmm_ranking_term(safe_kind, term)
        safe_limit = max(1, min(100, int(limit or 100)))
        key = metadata_cache_key("v2", safe_kind, safe_term, safe_limit)
        cache = self.metadata_cache
        cached = cache.cache_get("dmm_ranking", key)
        if (not force_refresh and isinstance(cached, dict) and cached.get("items")
                and not ranking_has_missing_pages(cached, safe_limit)):
            self.services.log("info", "metadata-cache", "DMM 榜单命中 SQLite 缓存", {
                "stage": "dmm_ranking_cache_hit", "kind": safe_kind, "term": safe_term, "limit": safe_limit})
            return self.public_dmm_ranking(cached, cached=True)
        old = cache.cache_get("dmm_ranking", key, allow_stale=True)
        has_old = isinstance(old, dict) and bool(old.get("items"))
        if has_old and prefer_cache and not force_refresh:
            return dict(self.public_dmm_ranking(old, cached=True), stale=True, refresh=True,
                        partial=ranking_has_missing_pages(old, safe_limit))

        def load():
            data = dmm.get_ranking(safe_kind, safe_term, safe_limit, force_refresh=force_refresh)
            if (not isinstance(data, dict) or not isinstance(data.get("items"), list)
                    or data.get("kind", safe_kind) != safe_kind
                    or normalize_dmm_ranking_term(safe_kind, data.get("term", safe_term)) != safe_term):
                raise ValueError("榜单格式或类型不符，未更新缓存")
            data = dict(data, kind=safe_kind, term=safe_term)
            public = self.public_dmm_ranking(data, cached=False)
            if not public["items"]:
                raise ValueError("榜单为空，未更新缓存")
            if ranking_has_missing_pages(data, safe_limit):
                self.services.log("warning", "metadata-cache", "榜单分页不完整，未更新缓存", {
                    "stage": "dmm_ranking_partial", "kind": safe_kind, "term": safe_term,
                    "received": len(data["items"]), "limit": safe_limit})
                if has_old:
                    public = self.public_dmm_ranking(old, cached=True)
                return dict(public, partial=True, failed=True, stale=has_old)
            if cache.cache_set("dmm_ranking", key, data, METADATA_DMM_RANKING_TTL) is False:
                public["storage_failed"] = True
            if safe_kind == "movie":
                self.details.remember_av_summaries([item for item in data["items"] if isinstance(item, dict)])
            return public
        try:
            return cache.refresh("dmm_ranking", key, load)
        except Exception:
            if not has_old:
                raise
            self.services.log("warning", "metadata-cache", "榜单更新失败，保留上次结果",
                              {"stage": "dmm_ranking_stale", "kind": safe_kind, "term": safe_term})
            return dict(self.public_dmm_ranking(old, cached=True), stale=True, failed=True)
