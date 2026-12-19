"""Manage cached performer identities, manual aliases and record merging."""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException, Request

from ..catalog import (
    bad_actress_name,
    normalize_alias_list,
    normalize_image_fields,
    normalized_person_name,
    normalized_source_name,
    person_name_aliases,
    source_chain_for_item,
)
from ..dependencies import ControllerServices


METADATA_DETAIL_TTL = int(os.getenv("SUBSCRIPTION_METADATA_DETAIL_TTL_SECONDS", "2592000"))


def actor_identity_cache_key(value: object) -> str:
    normalized = normalized_person_name(value)
    return f"name:{normalized}" if normalized else ""


def actor_identity_payload(item: dict[str, Any], *, match_reason: str = "", confidence: str = "") -> dict[str, Any]:
    item = normalize_image_fields(item)
    name = str(item.get("name") or item.get("dmm_name") or item.get("id") or "").strip()
    if not name or bad_actress_name(name):
        return {}
    payload = {
        "id": str(item.get("id") or name).strip(),
        "display_name": name,
        "name": name,
        "aliases": sorted(person_name_aliases(name) | person_name_aliases(item.get("dmm_name"))),
        "source_chain": source_chain_for_item(item),
        "source": normalized_source_name(item.get("source")),
        "javdb_id": str(item.get("javdb_id") or (item.get("id") if normalized_source_name(item.get("source")) == "javdb" else "") or "").strip(),
        "dmm_name": str(item.get("dmm_name") or "").strip(),
        "dmm_url": str(item.get("dmm_url") or "").strip(),
        "javlibrary_star_id": str(item.get("javlibrary_star_id") or item.get("star_id") or "").strip(),
        "cover": str(item.get("cover") or "").strip(),
        "latest_cover": str(item.get("latest_cover") or "").strip(),
        "latest_av_id": str(item.get("latest_av_id") or "").strip(),
        "latest_title": str(item.get("latest_title") or "").strip(),
        "latest_date": str(item.get("latest_date") or "").strip(),
        "match_reason": match_reason or str(item.get("match_reason") or "").strip() or "identity_observed",
        "confidence": confidence or str(item.get("confidence") or "").strip() or "medium",
        "updated_at": time.time(),
    }
    return {key: value for key, value in payload.items() if value not in ("", [], {}, None)}


def actor_identity_canonical_id(payload: dict[str, Any]) -> str:
    for key in ("javdb_id", "javlibrary_star_id", "dmm_url", "canonical_id", "display_name", "name", "dmm_name", "id"):
        value = str(payload.get(key) or "").strip()
        if not value:
            continue
        if key == "dmm_url":
            return f"dmm_url:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"
        if key in {"javdb_id", "javlibrary_star_id"}:
            return f"{key}:{value.lower()}"
        normalized = normalized_person_name(value)
        if normalized:
            return f"actor:{normalized}"
    return ""


def manual_actor_identity_payload(payload: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(existing or {})
    data = {**base, **(payload or {})}
    display_name = str(data.get("display_name") or data.get("name") or data.get("dmm_name") or data.get("id") or "").strip()
    aliases = normalize_alias_list(data.get("aliases"))
    for value in (display_name, data.get("name"), data.get("dmm_name"), data.get("id")):
        text = str(value or "").strip()
        if text and normalized_person_name(text) not in {normalized_person_name(alias) for alias in aliases}:
            aliases.append(text)
    result = {
        "canonical_id": str(data.get("canonical_id") or "").strip(),
        "id": str(data.get("id") or data.get("javdb_id") or display_name).strip(),
        "display_name": display_name,
        "name": str(data.get("name") or display_name).strip(),
        "aliases": aliases,
        "preferred_source": str(data.get("preferred_source") or "").strip().lower(),
        "source": str(data.get("source") or "manual").strip() or "manual",
        "source_chain": source_chain_for_item(data) or ["manual"],
        "javdb_id": str(data.get("javdb_id") or "").strip(),
        "dmm_name": str(data.get("dmm_name") or "").strip(),
        "dmm_url": str(data.get("dmm_url") or "").strip(),
        "javlibrary_star_id": str(data.get("javlibrary_star_id") or data.get("star_id") or "").strip(),
        "cover": str(data.get("cover") or "").strip(),
        "latest_cover": str(data.get("latest_cover") or "").strip(),
        "latest_av_id": str(data.get("latest_av_id") or "").strip(),
        "latest_title": str(data.get("latest_title") or "").strip(),
        "latest_date": str(data.get("latest_date") or "").strip(),
        "match_reason": "manual_identity",
        "confidence": "manual",
        "locked": bool(data.get("locked", True)),
        "manual": True,
        "updated_at": time.time(),
    }
    if not result["canonical_id"]:
        result["canonical_id"] = actor_identity_canonical_id(result)
    return {key: value for key, value in result.items() if value not in ("", [], {}, None)}


def actor_identity_lookup_keys(payload: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for value in [payload.get("display_name"), payload.get("name"), payload.get("dmm_name"), payload.get("id"), *(payload.get("aliases") or [])]:
        key = actor_identity_cache_key(value)
        if key:
            keys.add(key)
    if payload.get("javdb_id"):
        keys.add(f"javdb:{str(payload['javdb_id']).strip().lower()}")
    if payload.get("javlibrary_star_id"):
        keys.add(f"javlibrary:{str(payload['javlibrary_star_id']).strip().lower()}")
    if payload.get("dmm_url"):
        keys.add(f"dmm_url:{hashlib.sha256(str(payload['dmm_url']).encode('utf-8')).hexdigest()}")
    if payload.get("canonical_id"):
        keys.add(f"canonical:{str(payload['canonical_id']).strip().lower()}")
    return keys


def actor_identity_public_record(payload: dict[str, Any], *, origin: str, cache_key: str = "") -> dict[str, Any]:
    data = normalize_image_fields(dict(payload or {}))
    canonical_id = str(actor_identity_canonical_id(data) or data.get("canonical_id") or "").strip()
    aliases = normalize_alias_list(data.get("aliases"))
    display_name = str(data.get("display_name") or data.get("name") or data.get("dmm_name") or data.get("id") or "").strip()
    return {
        "canonical_id": canonical_id,
        "cache_key": cache_key,
        "origin": origin,
        "manual": bool(data.get("manual") or origin == "manual"),
        "locked": bool(data.get("locked")),
        "id": str(data.get("id") or data.get("javdb_id") or display_name).strip(),
        "display_name": display_name,
        "name": str(data.get("name") or display_name).strip(),
        "aliases": aliases,
        "preferred_source": str(data.get("preferred_source") or "").strip(),
        "source": str(data.get("source") or "").strip(),
        "source_chain": source_chain_for_item(data),
        "javdb_id": str(data.get("javdb_id") or "").strip(),
        "dmm_name": str(data.get("dmm_name") or "").strip(),
        "dmm_url": str(data.get("dmm_url") or "").strip(),
        "javlibrary_star_id": str(data.get("javlibrary_star_id") or data.get("star_id") or "").strip(),
        "cover": str(data.get("cover") or "").strip(),
        "latest_cover": str(data.get("latest_cover") or "").strip(),
        "latest_av_id": str(data.get("latest_av_id") or "").strip(),
        "latest_title": str(data.get("latest_title") or "").strip(),
        "latest_date": str(data.get("latest_date") or "").strip(),
        "match_reason": str(data.get("match_reason") or "").strip(),
        "confidence": str(data.get("confidence") or "").strip(),
        "updated_at": float(data.get("updated_at") or 0),
    }


def actor_identity_group_keys(record: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    canonical_id = str(record.get("canonical_id") or "").strip().lower()
    if canonical_id:
        keys.add(f"canonical:{canonical_id}")
    javdb_id = str(record.get("javdb_id") or "").strip().lower()
    if javdb_id:
        keys.add(f"javdb:{javdb_id}")
    javlibrary_star_id = str(record.get("javlibrary_star_id") or "").strip().lower()
    if javlibrary_star_id:
        keys.add(f"javlibrary:{javlibrary_star_id}")
    dmm_url = str(record.get("dmm_url") or "").strip()
    if dmm_url:
        keys.add(f"dmm_url:{hashlib.sha256(dmm_url.encode('utf-8')).hexdigest()}")
    for value in [
        record.get("display_name"),
        record.get("name"),
        record.get("dmm_name"),
        record.get("id"),
        *(record.get("aliases") or []),
    ]:
        normalized = normalized_person_name(value)
        if normalized:
            keys.add(f"name:{normalized}")
    return keys


def merge_actor_identity_public_records(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    if incoming.get("manual") and not result.get("manual"):
        result = {**incoming, "related": result.get("related", [])}
    for field in ("javdb_id", "dmm_name", "dmm_url", "javlibrary_star_id", "cover", "latest_cover", "latest_av_id", "latest_title", "latest_date"):
        if not result.get(field) and incoming.get(field):
            result[field] = incoming.get(field)
    if incoming.get("manual"):
        result["manual"] = True
        result["locked"] = bool(incoming.get("locked"))
        result["preferred_source"] = incoming.get("preferred_source") or result.get("preferred_source", "")
    aliases = normalize_alias_list([*(result.get("aliases") or []), *(incoming.get("aliases") or []), incoming.get("display_name"), incoming.get("name"), incoming.get("dmm_name")])
    result["aliases"] = aliases
    chain = []
    for item in [*(result.get("source_chain") or []), *(incoming.get("source_chain") or [])]:
        if item and item not in chain:
            chain.append(item)
    result["source_chain"] = chain
    related = result.setdefault("related", [])
    if incoming.get("cache_key") and incoming.get("cache_key") not in {row.get("cache_key") for row in related if isinstance(row, dict)}:
        related.append({"origin": incoming.get("origin"), "cache_key": incoming.get("cache_key")})
    result["updated_at"] = max(float(result.get("updated_at") or 0), float(incoming.get("updated_at") or 0))
    return result


@dataclass(frozen=True)
class ActorIdentities:
    services: ControllerServices
    cache_get: Callable[..., Any | None]
    cache_set: Callable[[str, str, Any, int], None]

    def remember_actor_identity(self, item: dict[str, Any], *, match_reason: str = "", confidence: str = "") -> dict[str, Any]:
        payload = actor_identity_payload(item, match_reason=match_reason, confidence=confidence)
        if not payload:
            return {}
        keys = set()
        for value in [payload.get("display_name"), payload.get("name"), payload.get("dmm_name"), payload.get("id")]:
            key = actor_identity_cache_key(value)
            if key:
                keys.add(key)
        if payload.get("javdb_id"):
            keys.add(f"javdb:{str(payload['javdb_id']).strip().lower()}")
        if payload.get("javlibrary_star_id"):
            keys.add(f"javlibrary:{str(payload['javlibrary_star_id']).strip().lower()}")
        if payload.get("dmm_url"):
            keys.add(f"dmm_url:{hashlib.sha256(str(payload['dmm_url']).encode('utf-8')).hexdigest()}")
        for key in keys:
            self.cache_set("actor_identity", key, payload, METADATA_DETAIL_TTL)
        return payload

    def cached_manual_actor_identity(self, query: object) -> dict[str, Any]:
        keys: list[str] = []
        key = actor_identity_cache_key(query)
        if key:
            keys.append(key)
        raw = str(query or "").strip()
        if raw:
            keys.extend([f"javdb:{raw.lower()}", f"javlibrary:{raw.lower()}", f"canonical:{raw.lower()}"])
        for cache_key in keys:
            cached = self.cache_get("actor_identity_manual", cache_key, allow_stale=True)
            if isinstance(cached, dict) and cached:
                return normalize_image_fields(cached)
        return {}

    def save_manual_actor_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        service = self.services.subscriptions()
        normalized = manual_actor_identity_payload(payload)
        normalized["canonical_id"] = actor_identity_canonical_id({**normalized, "canonical_id": ""})
        canonical_id = str(normalized.get("canonical_id") or "").strip()
        if not canonical_id:
            raise ValueError("缺少可识别的演员名称或外部 ID")
        normalized_lookup_keys = actor_identity_lookup_keys(normalized)
        normalized_group_keys = actor_identity_group_keys(actor_identity_public_record(normalized, origin="manual"))
        for row in service.list_metadata_cache("actor_identity_manual", limit=50000):
            data = row.get("data") if isinstance(row, dict) else {}
            if not isinstance(data, dict):
                continue
            data_canonical = str(data.get("canonical_id") or "").strip()
            data_lookup_keys = actor_identity_lookup_keys(data)
            data_group_keys = actor_identity_group_keys(actor_identity_public_record(data, origin="manual", cache_key=str(row.get("cache_key") or "")))
            if data_canonical == canonical_id or normalized_lookup_keys & data_lookup_keys or normalized_group_keys & data_group_keys:
                service.delete_metadata_cache("actor_identity_manual", str(row.get("cache_key") or ""))
        for key in actor_identity_lookup_keys(normalized):
            self.cache_set("actor_identity_manual", key, normalized, METADATA_DETAIL_TTL * 12)
        return normalized

    def cached_actor_identity(self, query: object) -> dict[str, Any]:
        manual = self.cached_manual_actor_identity(query)
        if manual:
            return manual
        keys: list[str] = []
        key = actor_identity_cache_key(query)
        if key:
            keys.append(key)
        raw = str(query or "").strip()
        if raw:
            keys.append(f"javdb:{raw.lower()}")
            keys.append(f"javlibrary:{raw.lower()}")
        for cache_key in keys:
            cached = self.cache_get("actor_identity", cache_key, allow_stale=True)
            if isinstance(cached, dict) and cached:
                return normalize_image_fields(cached)
        return {}

    def list_actor_identity_records(self, query: str = "", limit: int = 300) -> list[dict[str, Any]]:
        service = self.services.subscriptions()
        records: dict[str, dict[str, Any]] = {}
        key_index: dict[str, str] = {}

        def add(record: dict[str, Any]) -> None:
            key = str(record.get("canonical_id") or actor_identity_canonical_id(record) or record.get("cache_key") or "").strip()
            if not key:
                return
            group_keys = actor_identity_group_keys(record)
            candidate_ids = [key_index[group_key] for group_key in group_keys if group_key in key_index and key_index[group_key] in records]
            if key in records:
                candidate_ids.append(key)
            if not candidate_ids:
                records[key] = record
                for group_key in group_keys:
                    key_index[group_key] = key
                return
            primary = candidate_ids[0]
            merged = records.get(primary, {})
            for candidate in list(dict.fromkeys(candidate_ids[1:])):
                merged = merge_actor_identity_public_records(merged, records.pop(candidate))
                for index_key, index_value in list(key_index.items()):
                    if index_value == candidate:
                        key_index[index_key] = primary
            merged = merge_actor_identity_public_records(merged, record)
            records[primary] = merged
            for group_key in actor_identity_group_keys(merged) | group_keys:
                key_index[group_key] = primary

        for row in service.list_metadata_cache("actor_identity", limit=50000):
            data = row.get("data") if isinstance(row, dict) else {}
            if isinstance(data, dict):
                add(actor_identity_public_record(data, origin="auto", cache_key=str(row.get("cache_key") or "")))

        for actress in service.get_subscribed_actresses():
            if isinstance(actress, dict):
                add(actor_identity_public_record({**actress, "manual": False, "source": actress.get("source") or "subscription"}, origin="subscription", cache_key=f"subscription:{actress.get('id', '')}"))

        for row in service.list_metadata_cache("actor_identity_manual", limit=50000):
            data = row.get("data") if isinstance(row, dict) else {}
            if isinstance(data, dict):
                add(actor_identity_public_record(data, origin="manual", cache_key=str(row.get("cache_key") or "")))

        values = list(records.values())
        needle = normalized_person_name(query)
        if needle:
            values = [
                item for item in values
                if any(needle in normalized_person_name(value) for value in [
                    item.get("display_name"), item.get("name"), item.get("dmm_name"), item.get("javdb_id"), item.get("javlibrary_star_id"), *(item.get("aliases") or [])
                ])
            ]
        values.sort(key=lambda item: (1 if item.get("manual") else 0, float(item.get("updated_at") or 0), str(item.get("display_name") or "")), reverse=True)
        return values[: max(1, min(1000, int(limit or 300)))]

    def merge_manual_actor_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = payload.get("target") if isinstance(payload.get("target"), dict) else payload
        source_ids = payload.get("source_ids") if isinstance(payload.get("source_ids"), list) else []
        source_records = [
            item for item in self.list_actor_identity_records(limit=1000)
            if str(item.get("canonical_id") or "") in {str(value) for value in source_ids}
        ]
        merged = dict(target or {})
        for source in source_records:
            for field in ("javdb_id", "dmm_name", "dmm_url", "javlibrary_star_id", "cover", "latest_cover", "latest_av_id", "latest_title", "latest_date"):
                if not merged.get(field) and source.get(field):
                    merged[field] = source.get(field)
            merged["aliases"] = normalize_alias_list([*(merged.get("aliases") or []), *(source.get("aliases") or []), source.get("display_name"), source.get("name"), source.get("dmm_name")])
        return self.save_manual_actor_identity(merged)

    def api_list_actor_identities(self, q: str = "", limit: int = 300) -> dict[str, object]:
        return {"status": "ok", "identities": self.list_actor_identity_records(q, limit)}

    async def api_save_actor_identity(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="身份锚点格式不正确")
        try:
            identity = self.save_manual_actor_identity(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "identity": actor_identity_public_record(identity, origin="manual")}

    async def api_merge_actor_identity(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="身份合并格式不正确")
        try:
            identity = self.merge_manual_actor_identity(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "identity": actor_identity_public_record(identity, origin="manual")}

    async def api_delete_actor_identity_alias(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求格式不正确")
        canonical_id = str(payload.get("canonical_id") or "").strip()
        alias = str(payload.get("alias") or "").strip()
        if not canonical_id or not alias:
            raise HTTPException(status_code=400, detail="缺少 canonical_id 或 alias")
        current = next((item for item in self.list_actor_identity_records(limit=1000) if str(item.get("canonical_id") or "") == canonical_id), None)
        if not current:
            raise HTTPException(status_code=404, detail="身份锚点不存在")
        alias_key = normalized_person_name(alias)
        current["aliases"] = [item for item in current.get("aliases") or [] if normalized_person_name(item) != alias_key]
        identity = self.save_manual_actor_identity(current)
        return {"status": "ok", "identity": actor_identity_public_record(identity, origin="manual")}

    def api_delete_actor_identity(self, canonical_id: str) -> dict[str, object]:
        target = str(canonical_id or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="缺少 canonical_id")
        service = self.services.subscriptions()
        removed = 0
        for row in service.list_metadata_cache("actor_identity_manual", limit=50000):
            data = row.get("data") if isinstance(row, dict) else {}
            if isinstance(data, dict) and str(data.get("canonical_id") or "").strip() == target:
                if service.delete_metadata_cache("actor_identity_manual", str(row.get("cache_key") or "")):
                    removed += 1
        if not removed:
            raise HTTPException(status_code=404, detail="人工身份锚点不存在")
        return {"status": "ok", "removed": removed}
