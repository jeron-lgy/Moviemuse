"""Apply actor limits to subscription choices and cleanup previews."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..catalog import GLOBAL_MAX_COACTORS, actor_count_for_limit, actor_count_from_summary, explain_match
from ..dependencies import ControllerServices


@dataclass(frozen=True)
class SubscriptionSelection:
    services: ControllerServices
    configured_max_coactors: Callable[[], int]
    hydrate_av_with_cached_summary: Callable[[dict[str, Any]], dict[str, Any]]
    prepare_subscription_av_payload: Callable[..., dict[str, Any]]
    public_metadata_item: Callable[[dict[str, Any]], dict[str, Any]]
    resolve_av_actors_for_limit: Callable[[dict[str, Any]], list[dict[str, str]]]

    def av_within_global_actor_limit(self, av: dict[str, Any], *, max_coactors: int | None = None) -> bool:
        safe_max = max(1, min(GLOBAL_MAX_COACTORS, int(max_coactors or self.configured_max_coactors())))
        return actor_count_from_summary(av) <= safe_max

    def actor_limit_verification(self, av: dict[str, Any], *, max_coactors: int | None = None, context: str = "") -> dict[str, Any]:
        safe_max = max(1, min(GLOBAL_MAX_COACTORS, int(max_coactors or self.configured_max_coactors())))
        payload = self.prepare_subscription_av_payload(av)
        actors = self.resolve_av_actors_for_limit(payload)
        actor_count = actor_count_for_limit(payload, actors)
        if actors:
            payload["actresses"] = actors
        ok = actor_count <= safe_max
        result = {
            "ok": ok,
            "payload": payload,
            "actors": actors,
            "actor_count": actor_count,
            "max_coactors": safe_max,
            "reason": "" if ok else f"共演人数 {actor_count} 超过限制 {safe_max}",
        }
        if not ok:
            self.services.log("info", "subscription", "最终动作前跳过超过共演人数限制的番号", {
                "stage": "actor_limit_final_skip",
                "context": context,
                "av_id": payload.get("id", av.get("id", "")),
                "actor_count": actor_count,
                "max_coactors": safe_max,
                "title": payload.get("title", ""),
            })
        return result

    def filter_avs_by_actor_limit(self, items: list[dict[str, Any]], *, context: str = "", max_coactors: int | None = None) -> list[dict[str, Any]]:
        safe_max = max(1, min(GLOBAL_MAX_COACTORS, int(max_coactors or self.configured_max_coactors())))
        result: list[dict[str, Any]] = []
        skipped = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            actor_count = actor_count_from_summary(item)
            if actor_count > safe_max:
                skipped += 1
                continue
            result.append(item)
        if skipped:
            self.services.log("info", "subscription", "已按全局共演人数过滤番号", {
                "stage": "global_actor_limit_filter",
                "context": context,
                "max_coactors": safe_max,
                "kept": len(result),
                "skipped": skipped,
            })
        return result

    def subscribed_avs_with_global_filter(self, context: str = "subscribed_av") -> list[dict[str, Any]]:
        items = self.filter_avs_by_actor_limit(self.services.subscriptions().get_subscribed_av(), context=context)
        return [
            self.public_metadata_item(explain_match(self.hydrate_av_with_cached_summary(item), default_reason="subscription_list", default_confidence="medium"))
            for item in items
            if isinstance(item, dict)
        ]

    def dirty_subscription_candidates(self) -> list[dict[str, Any]]:
        dirty: list[dict[str, Any]] = []
        max_coactors = self.configured_max_coactors()
        for item in self.services.subscriptions().get_subscribed_av():
            if not isinstance(item, dict):
                continue
            actor_count = actor_count_from_summary(item)
            if actor_count > max_coactors:
                dirty.append({
                    "id": item.get("id", ""),
                    "title": item.get("title", ""),
                    "date": item.get("date", ""),
                    "actor_count": actor_count,
                    "max_coactors": max_coactors,
                    "reason": f"超过全局 {max_coactors} 人共演限制",
                })
        return dirty

    def cleanup_dirty_subscriptions(self, *, dry_run: bool = True) -> dict[str, Any]:
        candidates = self.dirty_subscription_candidates()
        removed: list[dict[str, Any]] = []
        if not dry_run:
            service = self.services.subscriptions()
            for item in candidates:
                av_id = str(item.get("id") or "")
                if av_id and service.unsubscribe_av(av_id):
                    removed.append(item)
            self.services.log("info", "subscription", "历史脏订阅清理完成", {
                "stage": "dirty_subscription_cleanup",
                "candidates": len(candidates),
                "removed": len(removed),
            })
        return {
            "dry_run": dry_run,
            "candidates": candidates,
            "removed": removed,
            "candidate_count": len(candidates),
            "removed_count": len(removed),
        }
