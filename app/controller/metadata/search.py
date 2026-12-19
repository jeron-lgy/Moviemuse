"""Actor identities, multi-source search and subscription candidates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..assets import allowed_external_url
from ..catalog import (
    GLOBAL_MAX_COACTORS,
    actor_count_from_summary,
    actress_lookup_name,
    append_source_chain,
    av_matches_actress,
    bad_actress_name,
    dmm_actress_queries,
    explain_match,
    merge_av_sources,
    normalize_image_fields,
    source_chain_for_item,
)
from ..dependencies import ControllerServices
from ..dmm_service import dmm
from ..javdb_service import javdb
from ..subscriptions.identities import ActorIdentities
from ..subscriptions.metadata import DMM_HOSTS
from .assets import public_metadata_item
from .cache import MetadataCache, metadata_cache_key
from .details import MetadataDetails, detail_needs_refresh
from .javlibrary import JavLibraryCatalog
from .listings import normalize_source_preference
from .sources import METADATA_ACTRESS_AVS_TTL, METADATA_PROFILE_TTL, METADATA_SEARCH_TTL


def actress_dmm_lookup_url(actress: dict[str, Any]) -> str:
    return str(actress.get("dmm_url") or "").strip()


def actress_javdb_lookup_id(actress: dict[str, Any]) -> str:
    javdb_id = str(actress.get("javdb_id") or "").strip()
    if javdb_id:
        return javdb_id
    source = str(actress.get("source") or "").lower()
    raw_id = str(actress.get("id") or "").strip()
    if source == "dmm":
        return ""
    return raw_id


def actress_identity_key(item: dict[str, Any]) -> str:
    name = str(item.get("name") or item.get("dmm_name") or "").strip().lower()
    if name and not bad_actress_name(name):
        return name
    return str(item.get("id") or "").strip().lower()


@dataclass
class CatalogSearch:
    actor_identities: ActorIdentities
    details: MetadataDetails
    services: ControllerServices
    filter_avs_by_actor_limit: Callable[..., list[dict[str, Any]]]
    metadata_cache: MetadataCache
    library_catalog: JavLibraryCatalog

    def merge_actress_sources(self, javdb_results: list[dict[str, Any]], dmm_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for raw in javdb_results:
            if not isinstance(raw, dict):
                continue
            item = public_metadata_item(dict(raw))
            item["source"] = str(item.get("source") or "javdb")
            item = append_source_chain(item, item["source"])
            if item["source"] == "javdb":
                item["javdb_id"] = str(item.get("id") or "").strip()
            item = explain_match(item, default_reason="actress_search", default_confidence="medium")
            key = actress_identity_key(item)
            if key:
                merged[key] = item
                self.actor_identities.remember_actor_identity(item, match_reason=str(item.get("match_reason") or ""), confidence=str(item.get("confidence") or ""))
        for raw in dmm_results:
            if not isinstance(raw, dict):
                continue
            item = public_metadata_item(dict(raw))
            item["source"] = "dmm"
            item = append_source_chain(item, "dmm")
            item["dmm_name"] = str(item.get("dmm_name") or item.get("name") or item.get("id") or "").strip()
            if item.get("url") and allowed_external_url(str(item.get("url") or ""), DMM_HOSTS):
                item["dmm_url"] = item.get("url")
            item = explain_match(item, default_reason="dmm_actress_search", default_confidence="high")
            key = actress_identity_key(item)
            if not key:
                continue
            existing = merged.get(key)
            if existing:
                combined = dict(existing)
                existing_source = str(existing.get("source") or "").strip()
                combined["source"] = existing_source if "dmm" in existing_source else f"{existing_source}+dmm".strip("+")
                combined = append_source_chain(combined, *source_chain_for_item(existing), *source_chain_for_item(item))
                combined["dmm_name"] = item.get("dmm_name") or item.get("name") or combined.get("dmm_name", "")
                combined["dmm_url"] = item.get("dmm_url") or combined.get("dmm_url", "")
                combined["latest"] = item.get("latest") or combined.get("latest")
                combined["latest_cover"] = item.get("latest_cover") or combined.get("latest_cover", "")
                combined["latest_av_id"] = item.get("latest_av_id") or combined.get("latest_av_id", "")
                combined["latest_title"] = item.get("latest_title") or combined.get("latest_title", "")
                combined["latest_date"] = item.get("latest_date") or combined.get("latest_date", "")
                if not combined.get("cover"):
                    combined["cover"] = item.get("cover", "")
                combined = explain_match(combined, default_reason="merged_actress_identity", default_confidence="high")
                merged[key] = combined
            else:
                merged[key] = item
            self.actor_identities.remember_actor_identity(merged[key], match_reason=str(merged[key].get("match_reason") or ""), confidence=str(merged[key].get("confidence") or ""))
        return list(merged.values())

    def enrich_dmm_actress_items(self, items: list[dict[str, Any]], actress: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        if not items:
            return []
        detail_limit = max(4, min(len(items), 8))
        verified: list[dict[str, Any]] = []
        for item in items[:detail_limit]:
            if not isinstance(item, dict):
                continue
            merged = dict(item)
            if actor_count_from_summary(merged) > GLOBAL_MAX_COACTORS:
                continue
            if av_matches_actress(merged, actress):
                verified.append(merged)
                continue
            title = str(item.get("title") or "").strip()
            if title and title.lower() != "product":
                continue
            url = str(item.get("url") or "")
            if url and allowed_external_url(url, DMM_HOSTS):
                try:
                    detail = self.details.cached_detail_for_url(url) or dmm.get_av_detail(item)
                    if detail:
                        self.details.store_av_detail(item, detail)
                        merged = {**item, **detail}
                except Exception as exc:
                    self.services.log("warning", "subscription", "DMM/FANZA 女优作品详情校验失败", {
                        "stage": "actress_dmm_detail_verify_error",
                        "actress": actress_lookup_name(actress),
                        "av_id": item.get("id", ""),
                        "url": url,
                        "error": str(exc),
                    })
            if av_matches_actress(merged, actress):
                verified.append(merged)
        for item in items[detail_limit:]:
            if not isinstance(item, dict):
                continue
            if actor_count_from_summary(item) > GLOBAL_MAX_COACTORS:
                continue
            if av_matches_actress(item, actress):
                verified.append(item)
        return verified

    def subscription_avs_for_actress(self, actress: dict[str, Any], limit: int = 100, *, include_dmm_detail: bool = False) -> list[dict[str, Any]]:
        actress = dict(actress or {})
        for identity_query in (actress.get("javdb_id"), actress.get("id"), actress.get("name"), actress.get("dmm_name")):
            identity = self.actor_identities.cached_actor_identity(identity_query)
            if not identity:
                continue
            for field in ("javdb_id", "dmm_name", "dmm_url", "javlibrary_star_id", "preferred_source", "cover", "latest_cover", "latest_av_id", "latest_title", "latest_date"):
                if identity.get(field) and not actress.get(field):
                    actress[field] = identity[field]
            if identity.get("name") and bad_actress_name(actress.get("name")):
                actress["name"] = identity["name"]
            break
        actress_id = str(actress.get("id") or "").strip()
        javdb_id = actress_javdb_lookup_id(actress)
        lookup_name = actress_lookup_name(actress)
        dmm_url = actress_dmm_lookup_url(actress)
        source_strategy = normalize_source_preference(actress.get("preferred_source"), "auto")
        javlibrary_star_id = str(actress.get("javlibrary_star_id") or "").strip()
        cache_key = metadata_cache_key("v9", "actress_avs", actress_id, javdb_id, lookup_name, dmm_url, javlibrary_star_id, source_strategy)
        cached = self.metadata_cache.cache_get("actress_avs", cache_key) if cache_key else None
        if isinstance(cached, list):
            cached = [
                public_metadata_item(explain_match({**item, "_cache_hit": True}, default_reason="sqlite_cache", default_confidence="high"))
                for item in cached
                if isinstance(item, dict)
            ]
            cached = self.filter_avs_by_actor_limit(cached, context="actress_avs_cache")
            self.details.remember_av_summaries(cached)
            self.services.log("info", "metadata-cache", "女优作品列表命中 SQLite 缓存", {
                "stage": "actress_avs_sqlite_cache_hit",
                "actress_id": actress_id,
                "actress": lookup_name,
                "count": len(cached),
            })
            return cached[:limit]

        javlibrary_results: list[dict[str, Any]] = []
        dmm_results: list[dict[str, Any]] = []
        javdb_results: list[dict[str, Any]] = []

        def fetch_dmm_actress() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            for query in dmm_actress_queries(actress):
                try:
                    rows = dmm.get_actress_avs(query, limit=min(max(limit, 40), 100), include_detail=False)
                    results.extend(self.enrich_dmm_actress_items(rows, {**actress, "dmm_name": query}, limit))
                except Exception as exc:
                    self.services.log("warning", "subscription", "DMM/FANZA 女优名字搜索失败", {
                        "stage": "actress_avs_dmm_search_error",
                        "actress_id": actress_id,
                        "actress": lookup_name,
                        "query": query,
                        "error": str(exc),
                    })
            if dmm_url and len(merge_av_sources(results)) < min(limit, 20):
                try:
                    page_results = dmm.get_listing_avs(dmm_url, limit=min(max(limit, 40), 100), include_detail=False)
                    results.extend(self.enrich_dmm_actress_items(page_results, actress, limit))
                except Exception as exc:
                    self.services.log("warning", "subscription", "DMM 女优专页作品读取失败，尝试按名字搜索", {
                        "stage": "actress_avs_dmm_url_error",
                        "actress_id": actress_id,
                        "actress": lookup_name,
                        "dmm_url": dmm_url,
                        "error": str(exc),
                    })
            return results

        def fetch_javdb_actress() -> list[dict[str, Any]]:
            if not self.details.javdb_source_enabled():
                self.services.log("info", "subscription", "JavDB 数据源已关闭，跳过女优作品读取", {
                    "stage": "javdb_source_disabled",
                    "context": "actress_avs",
                    "actress_id": actress_id,
                    "javdb_id": javdb_id,
                })
                return []
            if not javdb_id:
                return []
            try:
                return javdb.get_actress_avs(javdb_id, limit=limit)
            except Exception as exc:
                self.services.log("warning", "subscription", "JavDB 女优作品读取失败", {
                    "stage": "actress_avs_javdb_error",
                    "actress_id": actress_id,
                    "javdb_id": javdb_id,
                    "error": str(exc),
                })
                return []

        javlibrary_first = source_strategy == "javlibrary" or (source_strategy == "auto" and bool(javlibrary_star_id))
        if javlibrary_first and javlibrary_star_id:
            javlibrary_results = self.library_catalog.javlibrary_actor_avs(actress, limit, seed_avs=[])
            if len(merge_av_sources(javlibrary_results)) < min(limit, 20):
                dmm_results = fetch_dmm_actress()
            if len(merge_av_sources(javlibrary_results, dmm_results)) < min(limit, 20):
                javdb_results = fetch_javdb_actress()
        elif source_strategy == "javdb":
            javdb_results = fetch_javdb_actress()
            if len(merge_av_sources(javdb_results)) < min(limit, 20):
                dmm_results = fetch_dmm_actress()
            if len(merge_av_sources(javdb_results, dmm_results)) < min(limit, 20):
                javlibrary_results = self.library_catalog.javlibrary_actor_avs(actress, limit, seed_avs=merge_av_sources(dmm_results)[:6])
        else:
            dmm_results = fetch_dmm_actress()
            if len(merge_av_sources(dmm_results)) < min(limit, 20):
                javlibrary_results = self.library_catalog.javlibrary_actor_avs(actress, limit, seed_avs=merge_av_sources(dmm_results)[:6])
            if len(merge_av_sources(javdb_results, javlibrary_results, dmm_results)) < min(limit, 20):
                javdb_results = fetch_javdb_actress()
        dmm_results = [
            explain_match(append_source_chain(item, "dmm"), default_reason="actress_dmm_match", default_confidence="high")
            for item in dmm_results
            if isinstance(item, dict)
        ]
        javlibrary_results = [
            explain_match(append_source_chain(item, "javlibrary"), default_reason="actress_seed", default_confidence="high")
            for item in javlibrary_results
            if isinstance(item, dict)
        ]
        javdb_results = [
            explain_match(append_source_chain(item, "javdb"), default_reason="actress_javdb_fallback", default_confidence="medium")
            for item in javdb_results
            if isinstance(item, dict)
        ]
        merged = self.filter_avs_by_actor_limit(
            [public_metadata_item(explain_match(item, default_reason="actress_merged", default_confidence="medium")) for item in merge_av_sources(javdb_results, javlibrary_results, dmm_results)],
            context="actress_avs",
        )
        self.details.remember_av_summaries(merged)
        if cache_key and merged:
            self.metadata_cache.cache_set("actress_avs", cache_key, [public_metadata_item(item) for item in merged], METADATA_ACTRESS_AVS_TTL)
        self.services.log("info", "subscription", "女优作品数据源合并完成", {
            "stage": "actress_avs_merged",
            "actress_id": actress_id,
            "actress": lookup_name,
            "source_strategy": source_strategy,
            "javdb_count": len(javdb_results),
            "javlibrary_count": len(javlibrary_results),
            "dmm_count": len(dmm_results),
            "merged_count": len(merged),
        })
        return merged[:limit]

    def prepare_subscription_av_payload(self, av: dict[str, Any], *, allow_live_detail: bool = True) -> dict[str, Any]:
        payload = dict(av)
        cached_detail = self.details.cached_av_detail(payload)
        payload_url = str(payload.get("url") or "")
        if cached_detail and not detail_needs_refresh(cached_detail, payload_url):
            payload = {**payload, **cached_detail}
            payload["detail"] = cached_detail.get("detail") if isinstance(cached_detail.get("detail"), dict) else cached_detail
            return payload
        if not allow_live_detail:
            if cached_detail:
                payload = {**payload, **cached_detail}
                payload["detail"] = cached_detail.get("detail") if isinstance(cached_detail.get("detail"), dict) else cached_detail
            return payload
        if str(payload.get("source") or "").lower() == "dmm" and payload.get("url"):
            try:
                detail = self.details.cached_detail_for_url(str(payload.get("url") or "")) or dmm.get_av_detail(payload)
                if detail:
                    self.details.store_av_detail(payload, detail)
                    payload = {**payload, **detail}
                    payload["detail"] = detail.get("detail") if isinstance(detail.get("detail"), dict) else detail
            except Exception as exc:
                self.services.log("warning", "subscription", "DMM 番号详情补全失败", {
                    "stage": "dmm_detail_enrich_error",
                    "av_id": payload.get("id", ""),
                    "url": payload.get("url", ""),
                    "error": str(exc),
                })
        return payload

    def fetch_subscription_search(self, q: str, search_type: str) -> list[dict[str, Any]]:
        query = str(q or "").strip()
        if not query:
            return []
        if search_type == "actress":
            javdb_results: list[dict[str, Any]] = []
            dmm_results: list[dict[str, Any]] = []
            javlibrary_results: list[dict[str, Any]] = []
            dmm_works: list[dict[str, Any]] = []
            try:
                dmm_works = dmm.get_actress_avs(query, limit=12, include_detail=False)
                dmm_works = self.enrich_dmm_actress_items(dmm_works, {"id": query, "name": query, "dmm_name": query}, 12)
                dmm_works = self.filter_avs_by_actor_limit(dmm_works, context="actress_search_latest")
                self.details.remember_av_summaries(dmm_works)
                if dmm_works:
                    dmm_results = [{
                        "id": query,
                        "name": query,
                        "dmm_name": query,
                        "source": "dmm",
                        "latest": dmm_works[0],
                        "latest_cover": dmm_works[0].get("cover", ""),
                        "latest_av_id": dmm_works[0].get("id", ""),
                        "latest_title": dmm_works[0].get("title", ""),
                        "latest_date": dmm_works[0].get("date") or dmm_works[0].get("release_date") or "",
                    }]
            except Exception as exc:
                self.services.log("warning", "subscription", "DMM/FANZA 女优搜索失败", {
                    "stage": "actress_search_dmm_error",
                    "query": query,
                    "error": str(exc),
                })
            if not dmm_results:
                jl_works = self.library_catalog.javlibrary_actor_avs({"id": query, "name": query}, 12, seed_avs=dmm_works[:3])
                if jl_works:
                    self.details.remember_av_summaries(jl_works)
                    javlibrary_results = [{
                        "id": query,
                        "name": query,
                        "source": "javlibrary",
                        "latest": jl_works[0],
                        "latest_cover": jl_works[0].get("cover", ""),
                        "latest_av_id": jl_works[0].get("id", ""),
                        "latest_title": jl_works[0].get("title", ""),
                        "latest_date": jl_works[0].get("date") or jl_works[0].get("release_date") or "",
                    }]
            if self.details.javdb_source_enabled() and not dmm_results and not javlibrary_results:
                try:
                    javdb_results = javdb.search_actress(query)
                except Exception as exc:
                    self.services.log("warning", "subscription", "JavDB 女优搜索失败", {
                        "stage": "actress_search_javdb_error",
                        "query": query,
                        "error": str(exc),
                    })
            results = self.merge_actress_sources(javdb_results + javlibrary_results, dmm_results)
            return [public_metadata_item(item) for item in results if isinstance(item, dict)]
        dmm_avs: list[dict[str, Any]] = []
        javdb_avs: list[dict[str, Any]] = []
        try:
            dmm_avs = dmm.search_av(query, limit=12, include_detail=True)
        except Exception as exc:
            self.services.log("warning", "subscription", "DMM/FANZA 番号搜索失败", {"stage": "av_search_dmm_error", "query": query, "error": str(exc)})
        if self.details.javdb_source_enabled() and not dmm_avs:
            try:
                javdb_avs = javdb.search_av(query)
            except Exception as exc:
                self.services.log("warning", "subscription", "JavDB 番号搜索失败", {"stage": "av_search_javdb_error", "query": query, "error": str(exc)})
        dmm_avs = [
            explain_match(append_source_chain(item, "dmm"), default_reason="exact_av_id", default_confidence="high")
            for item in dmm_avs
            if isinstance(item, dict)
        ]
        javdb_avs = [
            explain_match(append_source_chain(item, "javdb"), default_reason="javdb_av_fallback", default_confidence="medium")
            for item in javdb_avs
            if isinstance(item, dict)
        ]
        results = self.filter_avs_by_actor_limit(
            [explain_match(item, default_reason="av_search", default_confidence="medium") for item in merge_av_sources(dmm_avs, javdb_avs)],
            context="av_search",
        )
        self.details.remember_av_summaries(results)
        return [public_metadata_item(item) for item in results]

    def cached_subscription_search(self, q: str, search_type: str) -> list[dict[str, Any]]:
        query = str(q or "").strip()
        safe_type = "actress" if search_type == "actress" else "av"
        key = metadata_cache_key("v8", safe_type, query)
        result = self.metadata_cache.cached_metadata(
            "subscription_search",
            key,
            METADATA_SEARCH_TTL,
            lambda: self.fetch_subscription_search(query, safe_type),
        )
        if not isinstance(result, list):
            return []
        return [
            explain_match(normalize_image_fields(item), default_reason=f"{safe_type}_search", default_confidence="medium") if isinstance(item, dict) else item
            for item in result
        ]

    def cached_actress_profile(self, actress_id: str) -> dict[str, Any]:
        if not self.details.javdb_source_enabled():
            stale = self.metadata_cache.cache_get("actress_profile", metadata_cache_key("profile", actress_id), allow_stale=True)
            return stale if isinstance(stale, dict) else {}
        key = metadata_cache_key("profile", actress_id)
        result = self.metadata_cache.cached_metadata(
            "actress_profile",
            key,
            METADATA_PROFILE_TTL,
            lambda: javdb.get_actress_profile(actress_id) or {},
        )
        return result if isinstance(result, dict) else {}

    def cached_actress_identity(self, query: str) -> dict[str, Any]:
        value = str(query or "").strip()
        if not value:
            return {}
        local_identity = self.actor_identities.cached_actor_identity(value)
        if local_identity:
            return explain_match(local_identity, default_reason="actor_identity_cache", default_confidence="high")
        candidates = self.cached_subscription_search(value, "actress")
        if not candidates:
            return {}
        value_key = value.lower()
        for item in candidates:
            if not isinstance(item, dict):
                continue
            if str(item.get("name") or "").strip().lower() == value_key or str(item.get("id") or "").strip().lower() == value_key:
                return item
        return next((item for item in candidates if isinstance(item, dict)), {})
