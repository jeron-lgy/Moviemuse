"""Maker identity, source selection and listing aggregation."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..assets import allowed_external_url
from ..catalog import append_source_chain, av_date_key, canonical_av_id, explain_match, merge_av_sources
from ..dependencies import ControllerServices
from ..dmm_service import dmm
from ..javdb_service import javdb
from ..subscriptions.identities import METADATA_DETAIL_TTL
from ..subscriptions.metadata import DMM_HOSTS, JAVDB_HOSTS
from .assets import public_metadata_item
from .cache import MetadataCache
from .details import MetadataDetails
from .javlibrary import JavLibraryCatalog, javlibrary_urls_for_maker
from .sources import (
    DMM_MAKER_ALIASES,
    DMM_MAKER_LIST_URLS,
    DMM_MAKER_PRIMARY_LABELS,
    DMM_MAKER_SEARCH_TERMS,
    JAVLIBRARY_MAKER_URLS,
    METADATA_MAKER_LISTING_TTL,
)


def maker_identity_key(value: object) -> str:
    key = str(value or "").strip().lower()
    return f"name:{key}" if key else ""


def normalize_source_preference(value: object, fallback: str = "auto") -> str:
    source = str(value or "").strip().lower()
    return source if source in {"auto", "javlibrary", "dmm", "javdb"} else fallback


def dmm_listing_urls_for_maker(maker_name: str) -> list[str]:
    key = str(maker_name or "").strip().lower()
    return list(DMM_MAKER_LIST_URLS.get(key, []))


def dmm_search_terms_for_maker(maker_name: str) -> list[str]:
    key = str(maker_name or "").strip().lower()
    terms = list(DMM_MAKER_SEARCH_TERMS.get(key, ()))
    if maker_name and maker_name not in terms:
        terms.append(maker_name)
    return [term for term in terms if str(term or "").strip()]


def dmm_detail_matches_maker(item: dict[str, Any], maker_name: str) -> bool:
    maker = str(item.get("maker") or "").strip().lower()
    if not maker:
        nested = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        maker = str(nested.get("maker") or "").strip().lower()
    if not maker:
        return True
    key = str(maker_name or "").strip().lower()
    aliases = DMM_MAKER_ALIASES.get(key, (key,))
    return any(str(alias or "").strip().lower() and str(alias or "").strip().lower() in maker for alias in aliases)


def dmm_primary_label_aliases(maker_name: str) -> tuple[str, ...]:
    key = str(maker_name or "").strip().lower()
    return DMM_MAKER_PRIMARY_LABELS.get(key, ())


def dmm_item_label(item: dict[str, Any]) -> str:
    label = str(item.get("label") or "").strip()
    if label:
        return label
    nested = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    return str(nested.get("label") or "").strip()


def dmm_detail_matches_primary_label(item: dict[str, Any], maker_name: str) -> bool:
    label = dmm_item_label(item).lower()
    if not label:
        return False
    return any(str(alias or "").strip().lower() and str(alias or "").strip().lower() in label for alias in dmm_primary_label_aliases(maker_name))


def prioritize_dmm_maker_labels(items: list[dict[str, Any]], maker_name: str, limit: int) -> list[dict[str, Any]]:
    if not dmm_primary_label_aliases(maker_name):
        return items
    preferred: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in merge_av_sources(items):
        av_id = canonical_av_id(item.get("id"))
        if not av_id or av_id in seen:
            continue
        seen.add(av_id)
        if dmm_detail_matches_primary_label(item, maker_name):
            preferred.append({**item, "source_scope": "label"})
        else:
            fallback.append({**item, "source_scope": "maker"})
    return preferred or fallback


def sort_maker_listing_items(items: list[dict[str, Any]], maker_name: str) -> list[dict[str, Any]]:
    if not dmm_primary_label_aliases(maker_name):
        return sorted(items, key=lambda item: (av_date_key(item), str(item.get("id") or "")), reverse=True)

    def key(item: dict[str, Any]) -> tuple[int, str, str]:
        label_rank = 1 if str(item.get("source_scope") or "").lower() == "label" or dmm_detail_matches_primary_label(item, maker_name) else 0
        return (label_rank, av_date_key(item), str(item.get("id") or ""))

    return sorted(items, key=key, reverse=True)


@dataclass
class MakerListings:
    metadata_cache: MetadataCache
    services: ControllerServices
    details: MetadataDetails
    filter_avs_by_actor_limit: Callable[..., list[dict[str, Any]]]
    library_catalog: JavLibraryCatalog

    def remember_maker_identity(self, maker_name: str) -> dict[str, Any]:
        name = str(maker_name or "").strip()
        if not name:
            return {}
        key = str(name).strip().lower()
        payload = {
            "id": key,
            "display_name": name,
            "name": name,
            "dmm_listing_urls": dmm_listing_urls_for_maker(name),
            "dmm_primary_labels": list(dmm_primary_label_aliases(name)),
            "javlibrary_urls": javlibrary_urls_for_maker(name),
            "javdb_url": next(
                (str(item.get("url") or "") for item in self.services.subscriptions().get_settings().get("pinned_makers") or []
                 if isinstance(item, dict) and str(item.get("name") or "").strip().lower() == key),
                "",
            ),
            "match_reason": "maker_config",
            "confidence": "high" if dmm_primary_label_aliases(name) or javlibrary_urls_for_maker(name) else "medium",
            "updated_at": time.time(),
        }
        payload = {k: v for k, v in payload.items() if v not in ("", [], {}, None)}
        cache_key = maker_identity_key(name)
        if cache_key:
            self.metadata_cache.cache_set("maker_identity", cache_key, payload, METADATA_DETAIL_TTL)
        return payload

    def maker_name_for_listing_url(self, page_url: str, explicit_name: str = "") -> str:
        name = str(explicit_name or "").strip()
        if name:
            return name
        target_url = str(page_url or "").strip()
        if not target_url:
            return ""
        for maker in self.services.subscriptions().get_settings().get("pinned_makers") or []:
            if not isinstance(maker, dict):
                continue
            if str(maker.get("url") or "").strip() == target_url:
                return str(maker.get("name") or "").strip()
        return ""

    def maker_listing_source_strategy(self, maker_name: str, page_url: str = "") -> str:
        key = str(maker_name or "").strip().lower()
        target_url = str(page_url or "").strip()
        for maker in self.services.subscriptions().get_settings().get("pinned_makers") or []:
            if not isinstance(maker, dict):
                continue
            maker_key = str(maker.get("name") or "").strip().lower()
            maker_url = str(maker.get("url") or "").strip()
            if (key and maker_key == key) or (target_url and maker_url == target_url):
                return normalize_source_preference(maker.get("preferred_listing_source") or maker.get("preferred_source"), "auto")
        if key in JAVLIBRARY_MAKER_URLS:
            return "javlibrary"
        return "auto"

    def enrich_dmm_maker_items(self, items: list[dict[str, Any]], maker_name: str, limit: int) -> list[dict[str, Any]]:
        if not items:
            return []
        target_limit = max(1, min(limit, len(items)))
        enriched: list[dict[str, Any]] = []
        for item in items[:target_limit]:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            detail = {}
            if url and allowed_external_url(url, DMM_HOSTS):
                try:
                    detail = self.details.cached_detail_for_url(url) or dmm.get_av_detail(item)
                    if detail:
                        self.details.store_av_detail(item, detail)
                except Exception as exc:
                    self.services.log("warning", "maker", "DMM/FANZA 厂牌详情校验失败，保留列表摘要", {
                        "stage": "maker_dmm_detail_enrich_error",
                        "maker": maker_name,
                        "av_id": item.get("id", ""),
                        "url": url,
                        "error": str(exc),
                    })
            merged = {**item, **detail} if detail else item
            if dmm_detail_matches_maker(merged, maker_name):
                enriched.append(merged)
        return prioritize_dmm_maker_labels(enriched, maker_name, limit)

    def fetch_listing_sources(self, page_url: str, maker_name: str, safe_limit: int, *, force_refresh: bool) -> list[dict[str, Any]]:
        if maker_name:
            self.remember_maker_identity(maker_name)
        javdb_results: list[dict[str, Any]] = []
        dmm_results: list[dict[str, Any]] = []
        javlibrary_results: list[dict[str, Any]] = []
        dmm_limit = min(80, max(safe_limit * 3, safe_limit + 14))
        source_strategy = self.maker_listing_source_strategy(maker_name, page_url)

        def fetch_dmm() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            if allowed_external_url(page_url, DMM_HOSTS):
                try:
                    results.extend(dmm.get_listing_avs(page_url, limit=dmm_limit, force_refresh=force_refresh))
                except Exception as exc:
                    self.services.log("warning", "maker", "DMM/FANZA 厂牌页面读取失败", {
                        "stage": "maker_dmm_page_listing_error",
                        "url": page_url,
                        "error": str(exc),
                    })
            mapped_dmm_urls = dmm_listing_urls_for_maker(maker_name)
            for dmm_url in mapped_dmm_urls:
                try:
                    results.extend(dmm.get_listing_avs(dmm_url, limit=dmm_limit, force_refresh=force_refresh))
                except Exception as exc:
                    self.services.log("warning", "maker", "DMM/FANZA 厂牌映射读取失败", {
                        "stage": "maker_dmm_mapped_listing_error",
                        "maker": maker_name,
                        "url": dmm_url,
                        "error": str(exc),
                    })
            if not mapped_dmm_urls or len(merge_av_sources(results)) < safe_limit:
                for term in dmm_search_terms_for_maker(maker_name):
                    try:
                        results.extend(dmm.get_maker_avs(term, limit=dmm_limit, force_refresh=force_refresh))
                    except Exception as exc:
                        self.services.log("warning", "maker", "DMM/FANZA 厂牌发售读取失败", {
                            "stage": "maker_dmm_listing_error",
                            "maker": maker_name,
                            "term": term,
                            "error": str(exc),
                        })
            if any("/mono/dvd/" in str(item.get("url") or "") for item in results):
                results = [item for item in results if "/mono/dvd/" in str(item.get("url") or "")]
            if maker_name:
                results = self.enrich_dmm_maker_items(results, maker_name, max(safe_limit * 2, safe_limit + 8))
            return results

        def fetch_javdb() -> list[dict[str, Any]]:
            if not self.details.javdb_source_enabled():
                self.services.log("info", "maker", "JavDB 数据源已关闭，跳过厂牌发售兜底", {
                    "stage": "javdb_source_disabled",
                    "context": "maker_listing",
                    "url": page_url,
                })
                return []
            if not allowed_external_url(page_url, JAVDB_HOSTS):
                return []
            try:
                return javdb.get_listing(page_url, limit=safe_limit, force_refresh=force_refresh)
            except Exception as exc:
                self.services.log("warning", "maker", "JavDB 厂牌发售读取失败", {
                    "stage": "maker_javdb_listing_error",
                    "url": page_url,
                    "error": str(exc),
                })
                return []

        if source_strategy == "javlibrary":
            javlibrary_results = self.library_catalog.javlibrary_maker_avs(maker_name, safe_limit)
            javlibrary_ids = {canonical_av_id(item.get("id")) for item in javlibrary_results if isinstance(item, dict)}
            if force_refresh or len(javlibrary_ids) < safe_limit:
                dmm_results = fetch_dmm()
                if len(javlibrary_ids) >= safe_limit:
                    dmm_results = [item for item in dmm_results if canonical_av_id(item.get("id")) in javlibrary_ids]
                if len(merge_av_sources(javlibrary_results, dmm_results)) < safe_limit:
                    javdb_results = fetch_javdb()
            else:
                self.services.log("info", "maker", "JavLibrary 厂牌列表已满足首屏，跳过同步 DMM 补全", {
                    "stage": "maker_javlibrary_fast_path",
                    "maker": maker_name,
                    "count": len(javlibrary_ids),
                    "limit": safe_limit,
                })
        elif source_strategy == "javdb":
            javdb_results = fetch_javdb()
            if len(merge_av_sources(javdb_results)) < safe_limit:
                javlibrary_results = self.library_catalog.javlibrary_maker_avs(maker_name, safe_limit)
            if len(merge_av_sources(javdb_results, javlibrary_results)) < safe_limit:
                dmm_results = fetch_dmm()
        else:
            dmm_results = fetch_dmm()
            if len(merge_av_sources(dmm_results)) < safe_limit or source_strategy == "auto":
                javlibrary_results = self.library_catalog.javlibrary_maker_avs(maker_name, safe_limit)
            if len(merge_av_sources(javdb_results, javlibrary_results, dmm_results)) < safe_limit:
                javdb_results = fetch_javdb()
        dmm_results = [
            explain_match(append_source_chain(item, "dmm"), default_reason="primary_label", default_confidence="high")
            for item in dmm_results
            if isinstance(item, dict)
        ]
        javlibrary_results = [
            explain_match(append_source_chain(item, "javlibrary"), default_reason="primary_label", default_confidence="high")
            for item in javlibrary_results
            if isinstance(item, dict)
        ]
        javdb_results = [
            explain_match(append_source_chain(item, "javdb"), default_reason="javdb_maker_fallback", default_confidence="low")
            for item in javdb_results
            if isinstance(item, dict)
        ]
        results = [
            public_metadata_item(explain_match(self.details.hydrate_av_with_cached_summary(item), default_reason="maker_listing", default_confidence="medium"))
            for item in merge_av_sources(javdb_results, javlibrary_results, dmm_results)
        ]
        results = self.filter_avs_by_actor_limit(results, context="maker_listing")
        results = sort_maker_listing_items(results, maker_name)
        self.services.log("info", "maker", "厂牌发售数据源合并完成", {
            "stage": "maker_listing_merged",
            "maker": maker_name,
            "source_strategy": source_strategy,
            "javdb_count": len(javdb_results),
            "javlibrary_count": len(javlibrary_results),
            "dmm_count": len(dmm_results),
            "merged_count": len(results),
        })
        return results

    def cached_listing(self, page_url: str, limit: int = 60, *, force_refresh: bool = False, maker_name: str = "") -> list[dict[str, Any]]:
        url = str(page_url or "").strip()
        if not url:
            return []
        safe_limit = max(1, min(60, int(limit or 60)))
        resolved_maker_name = self.maker_name_for_listing_url(url, maker_name)
        source_strategy = self.maker_listing_source_strategy(resolved_maker_name, url)
        key = hashlib.sha256(f"v21|{url}|{resolved_maker_name}|{source_strategy}".encode("utf-8")).hexdigest()
        if force_refresh:
            results = self.fetch_listing_sources(url, resolved_maker_name, safe_limit, force_refresh=True)
            if results:
                self.metadata_cache.cache_set("listing", key, [public_metadata_item(item) for item in results], METADATA_MAKER_LISTING_TTL)
                self.details.remember_av_summaries(results)
            return results[:safe_limit]
        cached = self.metadata_cache.cache_get("listing", key)
        cached_count = len(cached) if isinstance(cached, list) else 0
        if isinstance(cached, list) and cached_count > 0:
            result = [
                public_metadata_item(explain_match({**item, "_cache_hit": True}, default_reason="sqlite_cache", default_confidence="high"))
                for item in cached
                if isinstance(item, dict)
            ]
            self.services.log("info", "metadata-cache", "厂牌发售命中 SQLite 缓存", {
                "stage": "listing_sqlite_cache_hit",
                "maker": resolved_maker_name,
                "count": len(cached),
                "limit": safe_limit,
                "partial": len(cached) < safe_limit,
            })
            return self.filter_avs_by_actor_limit(result, context="listing_cache")[:safe_limit]
        else:
            result = self.fetch_listing_sources(url, resolved_maker_name, safe_limit, force_refresh=False)
            if result:
                self.metadata_cache.cache_set("listing", key, [public_metadata_item(item) for item in result], METADATA_MAKER_LISTING_TTL)
        items = self.filter_avs_by_actor_limit(result if isinstance(result, list) else [], context="listing_cache")
        self.details.remember_av_summaries([item for item in items if isinstance(item, dict)])
        return items[:safe_limit]
