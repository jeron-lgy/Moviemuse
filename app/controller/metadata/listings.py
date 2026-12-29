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

    def fetch_listing_sources(self, page_url: str, maker_name: str, safe_limit: int, *, force_refresh: bool,
                              report=None) -> list[dict[str, Any]]:
        if maker_name:
            self.remember_maker_identity(maker_name)
        javdb_results: list[dict[str, Any]] = []
        dmm_results: list[dict[str, Any]] = []
        javlibrary_results: list[dict[str, Any]] = []
        dmm_limit = min(80, max(safe_limit * 3, safe_limit + 14))
        source_strategy = self.maker_listing_source_strategy(maker_name, page_url)
        states = {"javdb": "skipped", "dmm": "skipped", "javlibrary": "skipped"}

        def fetch_dmm() -> list[dict[str, Any]]:
            states["dmm"] = "empty"
            results: list[dict[str, Any]] = []
            if allowed_external_url(page_url, DMM_HOSTS):
                try:
                    results.extend(dmm.get_listing_avs(page_url, limit=dmm_limit, force_refresh=force_refresh))
                except Exception as exc:
                    states["dmm"] = "error"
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
                    states["dmm"] = "error"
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
                        states["dmm"] = "error"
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
                states["javdb"] = "disabled"
                self.services.log("info", "maker", "JavDB 数据源已关闭，跳过厂牌发售兜底", {
                    "stage": "javdb_source_disabled",
                    "context": "maker_listing",
                    "url": page_url,
                })
                return []
            if not allowed_external_url(page_url, JAVDB_HOSTS):
                return []
            states["javdb"] = "empty"
            try:
                return javdb.get_listing(page_url, limit=safe_limit, force_refresh=force_refresh)
            except Exception as exc:
                states["javdb"] = "error"
                self.services.log("warning", "maker", "JavDB 厂牌发售读取失败", {
                    "stage": "maker_javdb_listing_error",
                    "url": page_url,
                    "error": str(exc),
                })
                return []

        def fetch_library():
            states["javlibrary"] = "empty"
            return self.library_catalog.javlibrary_maker_avs(maker_name, safe_limit, force=force_refresh, report=report)

        if source_strategy == "javlibrary":
            javlibrary_results = fetch_library()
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
                javlibrary_results = fetch_library()
            if len(merge_av_sources(javdb_results, javlibrary_results)) < safe_limit:
                dmm_results = fetch_dmm()
        else:
            dmm_results = fetch_dmm()
            if len(merge_av_sources(dmm_results)) < safe_limit or source_strategy == "auto":
                javlibrary_results = fetch_library()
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
        if report is not None:
            report["strategy"] = source_strategy
            visible = {canonical_av_id(item.get("id")) for item in results[:60]}
            for source, items in (("javlibrary", javlibrary_results), ("dmm", dmm_results), ("javdb", javdb_results)):
                count = len(visible.intersection(canonical_av_id(item.get("id")) for item in items) - {""})
                report[source] = count
                state = report.get(source + "_status", states[source])
                if count and state not in ("stale", "error", "partial"):
                    state = "ok"
                report[source + "_status"] = "partial" if state == "error" and count else state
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

    def cached_listing(self, page_url: str, limit: int = 60, *, force_refresh: bool = False,
                       maker_name: str = "", prefer_cache: bool = False, info=None) -> list[dict[str, Any]]:
        url = str(page_url or "").strip()
        if not url:
            return []
        limit = max(1, min(60, int(limit or 60)))
        name = self.maker_name_for_listing_url(url, maker_name)
        strategy = self.maker_listing_source_strategy(name, url)
        key = hashlib.sha256(f"v21|{url}|{name}|{strategy}".encode("utf-8")).hexdigest()
        cache = self.metadata_cache
        current = cache.cache_get("listing", key)
        previous = current or cache.cache_get("listing", key, allow_stale=True)
        previous = [v for v in previous if isinstance(v, dict)] if isinstance(previous, list) else []
        previous = self.filter_avs_by_actor_limit(previous, context="listing_cache")
        metadata = cache.cache_get("listing_info", key, allow_stale=True) if previous else {}
        metadata = metadata if isinstance(metadata, dict) else {}
        if previous and not metadata.get("fetched_at"):
            metadata["fetched_at"] = self.services.subscriptions().metadata_cache_updated_at("listing", key)

        def present(rows, details, *, cached=False, stale=False, refresh=False, failed=False):
            if info is not None:
                info.update(details, cached=cached, stale=stale, refresh=refresh, failed=failed,
                            total=len(rows), more=(limit < 60 and (len(rows) >= limit or
                                (bool(rows) and details.get("requested", 0) < 60))))
            if cached:
                return [public_metadata_item(explain_match({**item, "_cache_hit": True},
                    default_reason="sqlite_cache", default_confidence="high")) for item in rows[:limit]]
            return rows[:limit]

        # 15/29/... include the UI's single extra row. An incomplete first screen
        # stays instant. Explicit expansion may extend a short catalog to 60.
        expand = (limit > 15 and len(previous) < limit - 1
                  and (metadata.get("requested", 0) < 60 or metadata.get("partial")))
        if not force_refresh and previous and not expand and (current or prefer_cache):
            self.services.log("info", "metadata-cache", "厂牌发售命中 SQLite 缓存", {
                "stage": "listing_sqlite_cache_hit", "maker": name, "count": len(previous),
                "limit": limit, "partial": len(previous) < limit, "stale": not current})
            return present(previous, metadata, cached=True, stale=not current, refresh=not current)

        target = 60 if expand or force_refresh else max(limit, min(60, len(previous)))

        def load():
            report = {"requested": target}
            fresh = self.fetch_listing_sources(url, name, target, force_refresh=force_refresh, report=report)
            fresh = [r for r in fresh if isinstance(r, dict) and canonical_av_id(r.get("id"))]
            stale_only = report.get("javlibrary_status") == "stale" and not report.get("dmm") and not report.get("javdb")
            if not fresh or (stale_only and previous):
                raise ValueError("厂牌数据源未返回有效新内容")
            if stale_only:
                return fresh, report
            # Keep the existing list format for older versions. A short response
            # must not evict previously valid pages. New items take precedence.
            rows, seen = [], set()
            # A smaller in-flight request may have completed while this caller was waiting.
            saved = cache.cache_get("listing", key, allow_stale=True)
            prior = self.filter_avs_by_actor_limit([v for v in saved if isinstance(v, dict)],
                                                   context="listing_cache") if isinstance(saved, list) else previous
            for item in [*fresh, *prior]:
                code = canonical_av_id(item.get("id"))
                if not code or code in seen:
                    continue
                seen.add(code)
                rows.append(public_metadata_item(item))
                if len(rows) >= 60:
                    break
            if not rows:
                raise ValueError("厂牌没有可用条目")
            report.update(fetched_at=time.time(), retained=max(0, len(rows) - len(fresh)))
            if not self.services.subscriptions().set_metadata_entries(
                    key, {"listing": rows, "listing_info": report}, METADATA_MAKER_LISTING_TTL):
                report["storage_failed"] = True
            self.details.remember_av_summaries(fresh)
            return rows, report

        try:
            rows, report = cache.refresh("listing", key, load, capacity=target)
        except Exception:
            if not previous:
                raise
            self.services.log("warning", "metadata-cache", "厂牌更新失败，保留上次结果",
                              {"stage": "listing_stale", "maker": name})
            return present(previous, metadata, cached=True, stale=True, failed=True)
        if report.get("javlibrary_status") == "stale" and not report.get("fetched_at"):
            return present(rows, report, cached=True, stale=True, failed=True)
        return present(rows, report)
