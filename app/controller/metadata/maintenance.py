"""Scheduled maker, asset and ranking maintenance."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from ..assets import ASSET_CACHE_MAX_BYTES
from ..catalog import canonical_av_id, metadata_item_released
from ..dependencies import ControllerServices
from .assets import MetadataAssets
from .listings import MakerListings
from .rankings import DmmRankings
from .sources import MAKER_REFRESH_COVER_PREWARM_LIMIT, MAKER_REFRESH_PREWARM_LIMIT


@dataclass
class CacheMaintenance:
    services: ControllerServices
    listings: MakerListings
    metadata_assets: MetadataAssets
    rankings: DmmRankings

    def refresh_pinned_makers(self) -> dict[str, Any]:
        makers = self.services.subscriptions().get_settings().get("pinned_makers") or []
        refreshed: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        prewarm_limit = max(14, min(60, int(MAKER_REFRESH_PREWARM_LIMIT or 60)))
        cover_limit = max(0, min(prewarm_limit, int(MAKER_REFRESH_COVER_PREWARM_LIMIT or 0)))
        self.services.log("info", "maker", "开始刷新常驻厂牌", {
            "stage": "maker_refresh_start",
            "count": len(makers),
            "prewarm_limit": prewarm_limit,
            "cover_limit": cover_limit,
        })
        for maker in makers:
            name = str(maker.get("name") or "")
            url = str(maker.get("url") or "")
            try:
                started_at = time.time()
                info = {}
                results = self.listings.cached_listing(url, limit=prewarm_limit, force_refresh=True,
                                                       maker_name=name, info=info)
                if info.get("storage_failed"):
                    raise ValueError("厂牌列表已获取，写入缓存失败")
                if info.get("failed") or not results:
                    raise ValueError("未获取新列表，保留已有缓存")
                cover_cached = 0
                cover_errors = 0
                for item in results[:cover_limit]:
                    av_id = canonical_av_id(item.get("id")) if isinstance(item, dict) else ""
                    if not av_id:
                        continue
                    try:
                        before = self.services.subscriptions().get_asset_cache(av_id, "cover")
                        self.metadata_assets.prewarm_cover_asset(item)
                        after = self.services.subscriptions().get_asset_cache(av_id, "cover")
                        if after:
                            cover_cached += 1
                        elif before:
                            cover_cached += 1
                    except Exception as exc:
                        cover_errors += 1
                        self.services.log("warning", "maker", "厂牌封面预热失败", {
                            "stage": "maker_refresh_cover_error",
                            "name": name,
                            "av_id": av_id,
                            "error": str(exc),
                        })
                cache_probe = self.listings.cached_listing(url, limit=min(prewarm_limit, 15), force_refresh=False, maker_name=name)
                elapsed = round(time.time() - started_at, 2)
                item_result = {
                    "name": name,
                    "url": url,
                    "source_strategy": self.listings.maker_listing_source_strategy(name, url),
                    "sources": info,
                    "requested": prewarm_limit,
                    "cached_listing": len(results),
                    "first_screen_cache_ok": len(cache_probe) >= min(14, prewarm_limit),
                    "cover_checked": min(len(results), cover_limit),
                    "cover_cached": cover_cached,
                    "cover_errors": cover_errors,
                    "elapsed": elapsed,
                }
                refreshed.append(item_result)
                self.services.log("info", "maker", "厂牌刷新完成", {"stage": "maker_refresh_item_done", **item_result})
            except Exception as exc:
                errors.append({"name": name, "error": str(exc)})
                self.services.log("error", "maker", "厂牌刷新失败", {"stage": "maker_refresh_item_error", "name": name, "error": str(exc)})
        result = {
            "refreshed": refreshed,
            "errors": errors,
            "maker_count": len(makers),
            "partial_count": sum(bool(item["sources"].get("partial")) for item in refreshed),
            "refreshed_count": len(refreshed),
            "error_count": len(errors),
            "prewarm_limit": prewarm_limit,
            "cover_limit": cover_limit,
            "metadata_cache": self.services.subscriptions().metadata_cache_stats(),
            "asset_cache": self.services.subscriptions().asset_cache_stats(),
        }
        self.services.log("info", "maker", "常驻厂牌刷新完成", {"stage": "maker_refresh_done", **result})
        return result

    def freeze_released_asset_cache(self) -> dict[str, Any]:
        service = self.services.subscriptions()
        checked = 0
        frozen = 0
        for row in service.list_metadata_cache("av_summary", limit=50000):
            item = row.get("data") if isinstance(row.get("data"), dict) else {}
            if not item:
                continue
            av_id = canonical_av_id(item.get("id"))
            if not av_id or not metadata_item_released(item):
                continue
            checked += 1
            asset = service.get_asset_cache(av_id, "cover")
            if asset and not asset.get("immutable") and service.set_asset_immutable(av_id, "cover", True):
                frozen += 1
        self.services.log("info", "asset-cache", "已发售封面资产冻结完成", {
            "stage": "asset_freeze_released",
            "checked": checked,
            "frozen": frozen,
        })
        return {"checked": checked, "frozen": frozen}

    def maintain_asset_cache(self, max_bytes: int | None = None) -> dict[str, Any]:
        service = self.services.subscriptions()
        if max_bytes is None:
            try:
                max_mb = int(float(service.get_settings().get("asset_cache_max_mb") or 2048))
                max_bytes = max(0, max_mb * 1024 * 1024)
            except (TypeError, ValueError):
                max_bytes = ASSET_CACHE_MAX_BYTES
        freeze_result = self.freeze_released_asset_cache()
        cleanup_result = service.cleanup_asset_cache(max_bytes)
        stats = service.asset_cache_stats()
        result = {
            "freeze": freeze_result,
            "cleanup": cleanup_result,
            "asset_cache": stats,
            "max_bytes": max_bytes,
        }
        self.services.log("info", "asset-cache", "资产缓存维护完成", {"stage": "asset_maintenance_done", **result})
        return result

    def refresh_dmm_rankings(self) -> dict[str, Any]:
        targets = (
            ("movie", "week", "作品周榜"),
            ("movie", "monthly", "作品月榜"),
            ("actress", "monthly", "女优榜"),
        )
        refreshed: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        self.services.log("info", "ranking", "开始刷新 DMM/FANZA 榜单", {
            "stage": "ranking_refresh_start",
            "count": len(targets),
            "limit": 100,
        })
        for kind, term, label in targets:
            started_at = time.time()
            try:
                ranking = self.rankings.cached_dmm_ranking(kind, term, 100, force_refresh=True)
                if ranking.get("partial"):
                    raise ValueError("榜单分页不完整，未更新缓存")
                if ranking.get("storage_failed"):
                    raise ValueError("榜单已获取，写入缓存失败")
                if ranking.get("failed") or not ranking.get("items"):
                    raise ValueError("未获取新榜单，保留已有缓存")
                items = ranking.get("items") if isinstance(ranking.get("items"), list) else []
                missing_covers = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cover_url = str(item.get("cover") or item.get("image") or item.get("latest_cover") or "").strip()
                    if not cover_url or self.metadata_assets.dmm_cover_url_is_placeholder(cover_url):
                        missing_covers += 1
                item_result = {
                    "label": label,
                    "kind": kind,
                    "term": term,
                    "count": len(items),
                    "missing_covers": missing_covers,
                    "elapsed": round(time.time() - started_at, 2),
                }
                refreshed.append(item_result)
                self.services.log("info", "ranking", "DMM/FANZA 榜单刷新完成", {"stage": "ranking_refresh_item_done", **item_result})
            except Exception as exc:
                errors.append({"label": label, "kind": kind, "term": term, "error": str(exc)})
                self.services.log("error", "ranking", "DMM/FANZA 榜单刷新失败", {
                    "stage": "ranking_refresh_item_error",
                    "label": label,
                    "kind": kind,
                    "term": term,
                    "error": str(exc),
                })
        result = {
            "refreshed": refreshed,
            "errors": errors,
            "refreshed_count": len(refreshed),
            "error_count": len(errors),
            "metadata_cache": self.services.subscriptions().metadata_cache_stats(),
        }
        self.services.log("info", "ranking", "DMM/FANZA 榜单刷新结束", {"stage": "ranking_refresh_done", **result})
        return result
