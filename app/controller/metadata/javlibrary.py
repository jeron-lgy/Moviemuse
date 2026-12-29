"""JavLibrary actor mapping and listing lookups."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..catalog import (
    GLOBAL_MAX_COACTORS,
    actor_count_from_summary,
    actor_matches_actress,
    actress_aliases,
    actress_lookup_name,
    av_date_key,
    canonical_av_id,
    dmm_actress_queries,
    merge_av_sources,
    normalized_person_name,
    person_name_aliases,
)
from ..dependencies import ControllerServices
from ..javlibrary_service import javlibrary
from ..subscriptions.identities import METADATA_DETAIL_TTL
from .assets import public_metadata_item
from .cache import MetadataCache, metadata_cache_key
from .sources import (
    JAVLIBRARY_ACTOR_IDS,
    JAVLIBRARY_MAKER_URLS,
    METADATA_JAVLIBRARY_LIST_TTL,
    METADATA_JAVLIBRARY_MAP_TTL,
)


def javlibrary_seed_disallowed(seed: dict[str, Any]) -> bool:
    if actor_count_from_summary(seed) > GLOBAL_MAX_COACTORS:
        return True
    text = f"{seed.get('id') or ''} {seed.get('title') or ''}".lower()
    return any(token in text for token in (
        "best",
        "総集",
        "総集編",
        "合集",
        "精選",
        "精选",
        "オールスター",
        "all star",
        "コラボ",
        "collab",
        "×",
    ))


def javlibrary_get_listing_avs(url: str, limit: int, *, retries: int = 3, timeout_ms: int = 120000,
                              report=None) -> list[dict[str, Any]]:
    try:
        return javlibrary.get_listing_avs(url, limit=limit, retries=retries, timeout_ms=timeout_ms, report=report)
    except TypeError:
        return javlibrary.get_listing_avs(url, limit=limit)


def javlibrary_get_actor_avs(star_id: str, limit: int, *, retries: int = 3, timeout_ms: int = 120000) -> list[dict[str, Any]]:
    try:
        return javlibrary.get_actor_avs(star_id, limit=limit, retries=retries, timeout_ms=timeout_ms)
    except TypeError:
        return javlibrary.get_actor_avs(star_id, limit=limit)


def javlibrary_urls_for_maker(maker_name: str) -> list[str]:
    key = str(maker_name or "").strip().lower()
    return list(JAVLIBRARY_MAKER_URLS.get(key, []))


def javlibrary_maker_scope(url: str) -> str:
    target = str(url or "").lower()
    if "vl_label.php" in target:
        return "label"
    if "vl_maker.php" in target:
        return "maker"
    return ""


def sort_javlibrary_maker_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(item: dict[str, Any]) -> tuple[str, int, str]:
        scope = str(item.get("source_scope") or "").lower()
        scope_rank = 1 if scope == "label" else 0
        return (av_date_key(item), scope_rank, str(item.get("id") or ""))

    return sorted(items, key=key, reverse=True)


@dataclass
class JavLibraryCatalog:
    metadata_cache: MetadataCache
    services: ControllerServices

    def javlibrary_video_actresses(self, av_id: str) -> list[dict[str, Any]]:
        normalized_id = canonical_av_id(av_id)
        if not normalized_id:
            return []
        key = metadata_cache_key("video", normalized_id)
        cached = self.metadata_cache.cache_get("javlibrary_video_actors", key)
        if isinstance(cached, list):
            return [item for item in cached if isinstance(item, dict)]
        try:
            actors = javlibrary.get_video_actresses(normalized_id)
        except Exception as exc:
            stale = self.metadata_cache.cache_get("javlibrary_video_actors", key, allow_stale=True)
            if isinstance(stale, list):
                self.services.log("warning", "javlibrary", "JavLibrary 番号演员反查失败，返回过期缓存", {
                    "stage": "javlibrary_video_actors_stale",
                    "av_id": normalized_id,
                    "error": str(exc),
                })
                return [item for item in stale if isinstance(item, dict)]
            self.services.log("warning", "javlibrary", "JavLibrary 番号演员反查失败", {
                "stage": "javlibrary_video_actors_error",
                "av_id": normalized_id,
                "error": str(exc),
            })
            return []
        if actors:
            self.metadata_cache.cache_set("javlibrary_video_actors", key, actors, METADATA_DETAIL_TTL)
        return actors

    def cache_javlibrary_actor_map(self, name: str, star_id: str) -> None:
        target_id = str(star_id or "").strip()
        if not target_id:
            return
        for alias in person_name_aliases(name):
            self.metadata_cache.cache_set("javlibrary_actor_map", alias, target_id, METADATA_JAVLIBRARY_MAP_TTL)

    def javlibrary_actor_star_id(self, actress: dict[str, Any], seed_avs: list[dict[str, Any]] | None = None) -> str:
        anchored_star_id = str(actress.get("javlibrary_star_id") or "").strip()
        if anchored_star_id:
            for value in dmm_actress_queries(actress):
                self.cache_javlibrary_actor_map(value, anchored_star_id)
            return anchored_star_id
        for value in dmm_actress_queries(actress):
            normalized = normalized_person_name(value)
            if not normalized:
                continue
            cached = self.metadata_cache.cache_get("javlibrary_actor_map", normalized)
            if isinstance(cached, str) and cached.strip():
                return cached.strip()
            for name, star_id in JAVLIBRARY_ACTOR_IDS.items():
                if normalized_person_name(name) == normalized:
                    self.cache_javlibrary_actor_map(name, star_id)
                    return star_id
        targets = actress_aliases(actress)
        if not targets:
            return ""
        for seed in seed_avs or []:
            if not isinstance(seed, dict):
                continue
            if javlibrary_seed_disallowed(seed):
                continue
            av_id = canonical_av_id(seed.get("id") or seed.get("code"))
            if not av_id:
                continue
            actors = self.javlibrary_video_actresses(av_id)
            if len(actors) > GLOBAL_MAX_COACTORS:
                self.services.log("info", "javlibrary", "跳过超过共演人数限制的 JavLibrary 反查锚点", {
                    "stage": "javlibrary_actor_map_seed_skip",
                    "av_id": av_id,
                    "actor_count": len(actors),
                    "max_coactors": GLOBAL_MAX_COACTORS,
                })
                continue
            for actor in actors:
                star_id = str(actor.get("star_id") or actor.get("id") or "").strip()
                actor_name = str(actor.get("name") or "").strip()
                if not star_id or not actor_name:
                    continue
                if actor_matches_actress(actor, targets):
                    self.cache_javlibrary_actor_map(actor_name, star_id)
                    for value in dmm_actress_queries(actress):
                        self.cache_javlibrary_actor_map(value, star_id)
                    self.services.log("info", "javlibrary", "已通过番号详情反查 JavLibrary 女优 ID", {
                        "stage": "javlibrary_actor_map_from_video",
                        "actress": actress_lookup_name(actress),
                        "av_id": av_id,
                        "star_id": star_id,
                    })
                    return star_id
        return ""

    def javlibrary_actor_avs(self, actress: dict[str, Any], limit: int, seed_avs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        star_id = self.javlibrary_actor_star_id(actress, seed_avs=seed_avs)
        if not star_id:
            return []
        key = metadata_cache_key("star", star_id)
        cached = self.metadata_cache.cache_get("javlibrary_actor_avs", key)
        if isinstance(cached, list):
            return [
                item for item in cached
                if isinstance(item, dict) and not javlibrary_seed_disallowed({"id": item.get("id", ""), "title": item.get("title", "")})
            ][:limit]
        try:
            items = javlibrary_get_actor_avs(star_id, limit=max(limit, 20), retries=1, timeout_ms=60000)
        except Exception as exc:
            stale = self.metadata_cache.cache_get("javlibrary_actor_avs", key, allow_stale=True)
            if isinstance(stale, list):
                self.services.log("warning", "javlibrary", "JavLibrary 女优作品抓取失败，返回过期缓存", {
                    "stage": "javlibrary_actor_avs_stale",
                    "star_id": star_id,
                    "error": str(exc),
                })
                return [
                    item for item in stale
                    if isinstance(item, dict) and not javlibrary_seed_disallowed({"id": item.get("id", ""), "title": item.get("title", "")})
                ][:limit]
            self.services.log("warning", "javlibrary", "JavLibrary 女优作品抓取失败", {
                "stage": "javlibrary_actor_avs_error",
                "star_id": star_id,
                "error": str(exc),
            })
            return []
        actor_name = actress_lookup_name(actress)
        normalized: list[dict[str, Any]] = []
        for item in items:
            av_id = canonical_av_id(item.get("id") or item.get("code"))
            if not av_id:
                continue
            if javlibrary_seed_disallowed({"id": av_id, "title": item.get("title", "")}):
                continue
            payload = {
                **item,
                "id": av_id,
                "source": "javlibrary",
                "actresses": [{"name": actor_name}] if actor_name else [],
            }
            normalized.append(payload)
        if normalized:
            self.metadata_cache.cache_set("javlibrary_actor_avs", key, [public_metadata_item(item) for item in normalized], METADATA_JAVLIBRARY_LIST_TTL)
        return normalized[:limit]

    def javlibrary_maker_avs(self, maker_name: str, limit: int, *, force=False, report=None) -> list[dict[str, Any]]:
        urls = javlibrary_urls_for_maker(maker_name)
        if not urls:
            return []
        merged: list[dict[str, Any]] = []
        live = False
        for url in urls:
            scope = javlibrary_maker_scope(url)
            key = metadata_cache_key("url", url)
            cached = self.metadata_cache.cache_get("javlibrary_maker_avs", key)
            if isinstance(cached, list) and cached and not force and len(cached) >= limit:
                live = True
                merged.extend(
                    {**item, "source_scope": item.get("source_scope") or scope} for item in cached
                    if isinstance(item, dict) and not javlibrary_seed_disallowed({"id": item.get("id", ""), "title": item.get("title", "")})
                )
                continue
            try:
                page = {}
                items = javlibrary_get_listing_avs(url, limit=max(limit, 20), retries=0, timeout_ms=45000, report=page)
                normalized = []
                for item in items:
                    av_id = canonical_av_id(item.get("id") or item.get("code"))
                    if not av_id or javlibrary_seed_disallowed({"id": av_id, "title": item.get("title", "")}):
                        continue
                    normalized.append({**item, "id": av_id, "source": "javlibrary",
                                       "maker": maker_name, "source_scope": scope})
                if not normalized:
                    raise ValueError("厂牌页未解析到有效作品，请核对数据源")
            except Exception as exc:
                stale = self.metadata_cache.cache_get("javlibrary_maker_avs", key, allow_stale=True)
                if report is not None:
                    report["javlibrary_status"] = "stale" if stale else "error"
                if isinstance(stale, list):
                    self.services.log("warning", "javlibrary", "JavLibrary 厂牌抓取失败，返回过期缓存", {
                        "stage": "javlibrary_maker_avs_stale",
                        "maker": maker_name,
                        "url": url,
                        "error": str(exc),
                    })
                    merged.extend(
                        {**item, "source_scope": item.get("source_scope") or scope} for item in stale
                        if isinstance(item, dict) and not javlibrary_seed_disallowed({"id": item.get("id", ""), "title": item.get("title", "")})
                    )
                    continue
                self.services.log("warning", "javlibrary", "JavLibrary 厂牌抓取失败", {
                    "stage": "javlibrary_maker_avs_error",
                    "maker": maker_name,
                    "url": url,
                    "error": str(exc),
                })
                continue
            live = True
            prior = cached or self.metadata_cache.cache_get("javlibrary_maker_avs", key, allow_stale=True)
            existing = [item for item in prior if isinstance(item, dict)] if isinstance(prior, list) else []
            library = merge_av_sources(normalized, existing)[:60]
            if page.get("partial"):
                if report is not None:
                    report.update(partial=True, javlibrary_status="partial")
                # Don't extend the source TTL on a failed continuation.
                merged.extend(normalized)
                continue
            self.metadata_cache.cache_set("javlibrary_maker_avs", key, [public_metadata_item(item) for item in library], METADATA_JAVLIBRARY_LIST_TTL)
            merged.extend(normalized)
        if report is not None and live and report.get("javlibrary_status") in ("error", "stale"):
            report["javlibrary_status"] = "partial"
        dedupe_order = sorted(merged, key=lambda item: 1 if str(item.get("source_scope") or "").lower() == "label" else 0)
        return sort_javlibrary_maker_items(merge_av_sources(dedupe_order))[:limit]
