"""Metadata cache reads, writes and stale fallback when a source is unavailable."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..catalog import canonical_av_id
from ..dependencies import ControllerServices


def metadata_cache_key(*parts: object) -> str:
    return ":".join(str(part or "").strip().lower() for part in parts if str(part or "").strip())


@dataclass
class MetadataCache:
    services: ControllerServices

    def cache_get(self, namespace: str, key: str, *, allow_stale: bool = False) -> Any | None:
        return self.services.subscriptions().get_metadata_cache(namespace, key, allow_stale=allow_stale)

    def cache_set(self, namespace: str, key: str, value: Any, ttl_seconds: int) -> None:
        self.services.subscriptions().set_metadata_cache(namespace, key, value, ttl_seconds)

    def cached_metadata(self, namespace: str, key: str, ttl_seconds: int, fetch: Callable[[], Any]) -> Any:
        cached = self.cache_get(namespace, key)
        if cached is not None:
            self.services.log("info", "metadata-cache", "元数据缓存命中", {"stage": "metadata_cache_hit", "namespace": namespace, "key": key})
            return cached
        try:
            value = fetch()
        except Exception:
            stale = self.cache_get(namespace, key, allow_stale=True)
            if stale is not None:
                self.services.log("warning", "metadata-cache", "外站抓取失败，返回过期元数据缓存", {"stage": "metadata_cache_stale", "namespace": namespace, "key": key})
                return stale
            raise
        if value not in (None, "", [], {}):
            self.cache_set(namespace, key, value, ttl_seconds)
            self.services.log("info", "metadata-cache", "元数据缓存写入", {"stage": "metadata_cache_store", "namespace": namespace, "key": key, "ttl": ttl_seconds})
        return value

    def cached_av_summary(self, av_id: str) -> dict[str, Any]:
        normalized = canonical_av_id(av_id)
        cached = self.cache_get("av_summary", normalized)
        if isinstance(cached, dict) and (cached.get("date") or cached.get("release_date")):
            return cached
        detail = self.cache_get("av_detail", f"id:{normalized}")
        if isinstance(detail, dict):
            if isinstance(cached, dict):
                combined = dict(detail)
                combined.update({key: value for key, value in cached.items() if value not in ("", None, [], {})})
                return combined
            return detail
        return cached if isinstance(cached, dict) else {}
