"""Catalog IDs, metadata normalization and actor matching."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urlparse

from .dmm_service import dmm
from .scanner import normalize_catalog_digits


GLOBAL_MAX_COACTORS = 2

# A compact identifier with a trailing edition letter is a complete catalog
# number. Never strip that letter or guess another number for an automatic add.
STANDARD_LIBRARY_ID = re.compile(r"(?:[A-Z0-9]{2,16}-[0-9]{2,8}|[A-Z]{2,12}[0-9]{2,8}[A-Z])")


def is_vr_work(av: dict[str, Any]) -> bool:
    return "VR" in str(av.get("title") or "").upper()


def normalize_actor_items(items: object) -> list[dict[str, str]]:
    if not isinstance(items, list):
        items = [items] if items else []
    actors: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            actor_id = str(item.get("id") or item.get("code") or item.get("url") or "").strip()
            name = str(item.get("name") or item.get("value") or "").strip()
            url = str(item.get("url") or "").strip()
            source = str(item.get("source") or "").strip()
            dmm_name = str(item.get("dmm_name") or "").strip()
        else:
            actor_id = ""
            name = str(item or "").strip()
            url = ""
            source = ""
            dmm_name = ""
        actor_names = split_actor_names(name)
        is_split_group = len(actor_names) > 1
        for actor_name in actor_names:
            key = ((actor_id or url or actor_name) if not is_split_group else actor_name).lower()
            if not key or key in seen:
                continue
            seen.add(key)
            actor = {"id": actor_id if not is_split_group else "", "name": actor_name}
            if url and not is_split_group:
                actor["url"] = url
            if source:
                actor["source"] = source
            if dmm_name:
                actor["dmm_name"] = actor_name if is_split_group else dmm_name
            actors.append(actor)
    return actors


def split_actor_names(value: object) -> list[str]:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    if not text:
        return []
    parts = [part.strip() for part in re.split(r"\s*[、,|]\s*|\s{2,}", text) if part.strip()]
    if len(parts) > 1:
        return parts
    spaced = [part.strip() for part in text.split(" ") if part.strip()]
    if 2 <= len(spaced) <= 80 and all(1 <= len(part) <= 32 for part in spaced):
        return spaced
    return [text]


def av_date_key(item: dict[str, Any]) -> str:
    return str(item.get("date") or item.get("release_date") or "")[:10]


def canonical_av_id(value: object) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    compact = re.sub(r"[^A-Z0-9]", "", raw)
    compact = re.sub(r"(?:BOD|EC|R|V)$", "", compact)
    for prefix in ("FTKT", "ZTKT", "TKT", "TK"):
        if compact.startswith(prefix) and re.fullmatch(rf"{prefix}[A-Z]{{2,}}\d{{2,}}", compact):
            compact = compact[len(prefix) :]
            break
    match = re.fullmatch(r"([A-Z]{2,})(\d{1,})", compact)
    if not match:
        return raw
    return f"{match.group(1)}-{normalize_catalog_digits(match.group(2))}"


def av_id_parts(value: object) -> tuple[str, str]:
    match = re.fullmatch(r"([A-Z]{2,})-(\d{2,5})", canonical_av_id(value))
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def dmm_cid_candidates_from_item(item: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("url", "cover", "cover_url", "cover_proxy"):
        value = str(item.get(key) or "").strip()
        if value:
            values.append(value)
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    for key in ("url", "cover", "cover_url", "image"):
        value = str(detail.get(key) or "").strip()
        if value:
            values.append(value)
    candidates: list[str] = []
    for value in values:
        parsed = urlparse(value)
        text = f"{parsed.path}?{parsed.query}"
        for pattern in (
            r"(?:cid=|/cid=)([a-z0-9_]+)",
            r"/adult/([a-z0-9_]+)/",
            r"/([a-z0-9_]+?)(?:p[sl]|jp|pl|ps)?\.(?:jpg|webp|png)",
        ):
            for match in re.finditer(pattern, text, re.IGNORECASE):
                candidate = str(match.group(1) or "").strip()
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
    return candidates


def canonical_subscription_av_id(item: dict[str, Any]) -> str:
    av_id = canonical_av_id(item.get("id"))
    prefix, number = av_id_parts(av_id)
    source_chain = source_chain_for_item(item)
    has_dmm_source = "dmm" in source_chain or any("dmm.co.jp" in str(item.get(key) or "") for key in ("url", "cover", "cover_url"))
    if not has_dmm_source:
        return av_id
    for candidate in dmm_cid_candidates_from_item(item):
        normalized = dmm.normalize_av_id_from_cid(candidate)
        dmm_prefix, dmm_number = av_id_parts(normalized)
        if not dmm_prefix:
            continue
        if not av_id:
            return normalized
        if prefix == dmm_prefix and number.lstrip("0") == dmm_number.lstrip("0") and len(dmm_number) > len(number):
            return normalized
    return av_id


def normalized_source_name(value: object) -> str:
    source = str(value or "").strip().lower()
    aliases = {
        "fanza": "dmm",
        "dmm/fanza": "dmm",
        "javlibrary+flaresolverr": "javlibrary",
    }
    return aliases.get(source, source)


def source_chain_for_item(item: dict[str, Any]) -> list[str]:
    chain: list[str] = []
    raw_chain = item.get("source_chain")
    if isinstance(raw_chain, list):
        for value in raw_chain:
            source = normalized_source_name(value)
            if source and source not in chain:
                chain.append(source)
    source = normalized_source_name(item.get("source"))
    if source and source not in chain:
        chain.append(source)
    return chain


def append_source_chain(item: dict[str, Any], *sources: object) -> dict[str, Any]:
    result = dict(item)
    chain = source_chain_for_item(result)
    for value in sources:
        source = normalized_source_name(value)
        if source and source not in chain:
            chain.append(source)
    if chain:
        result["source_chain"] = chain
    return result


def explain_match(item: dict[str, Any], *, default_reason: str = "", default_confidence: str = "medium") -> dict[str, Any]:
    result = append_source_chain(item)
    reason = str(result.get("match_reason") or "").strip()
    confidence = str(result.get("confidence") or "").strip()
    source = normalized_source_name(result.get("source"))
    scope = str(result.get("source_scope") or "").strip().lower()
    if not reason:
        if result.get("_cache_hit"):
            reason = "sqlite_cache"
        elif scope == "label":
            reason = "primary_label"
        elif str(result.get("source_actor_match") or "").strip():
            reason = "actress_seed"
        elif default_reason:
            reason = default_reason
        elif source:
            reason = f"{source}_result"
    if not confidence:
        if reason in {"primary_label", "actress_seed", "exact_av_id", "sqlite_cache", "dmm_actress_search", "actress_dmm_match"}:
            confidence = "high"
        elif source in {"dmm", "javlibrary"}:
            confidence = "medium"
        else:
            confidence = default_confidence
    elif reason in {"primary_label", "actress_seed", "exact_av_id", "sqlite_cache", "dmm_actress_search", "actress_dmm_match"} and confidence in {"low", "medium"}:
        confidence = "high"
    if reason:
        result["match_reason"] = reason
    if confidence:
        result["confidence"] = confidence
    return result


def merge_av_sources(*sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for source in sources:
        for raw in source:
            if not isinstance(raw, dict):
                continue
            original_id = str(raw.get("id") or "").strip().upper()
            av_id = canonical_av_id(original_id)
            if not av_id:
                continue
            item = dict(raw)
            item["id"] = av_id
            item = append_source_chain(item)
            if original_id and original_id != av_id:
                item.setdefault("source_id", original_id)
            existing = merged.get(av_id)
            if not existing:
                merged[av_id] = item
                continue
            combined = dict(existing)
            for key, value in item.items():
                if key == "source_chain":
                    continue
                if value not in ("", None, [], {}):
                    combined[key] = value
            for value in source_chain_for_item(existing) + source_chain_for_item(item):
                combined = append_source_chain(combined, value)
            if isinstance(existing.get("detail"), dict) and isinstance(item.get("detail"), dict):
                combined["detail"] = {**existing["detail"], **item["detail"]}
            elif isinstance(existing.get("detail"), dict) and not combined.get("detail"):
                combined["detail"] = existing["detail"]
            merged[av_id] = combined
    return sorted(merged.values(), key=lambda item: (av_date_key(item), str(item.get("id") or "")), reverse=True)


def metadata_item_released(item: dict[str, Any]) -> bool:
    value = av_date_key(item)
    if not value:
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%d").date() <= date.today()
    except ValueError:
        return False


def normalize_cover_url(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if host.endswith("pics.dmm.co.jp"):
        return re.sub(r"(?i)(p)[st](\.(?:jpg|jpeg|png|webp)(?:\?.*)?)$", r"\1l\2", value)
    return value


def normalize_image_fields(item: dict[str, Any]) -> dict[str, Any]:
    payload = dict(item)
    for key in ("cover", "cover_url", "latest_cover", "poster", "image", "photo", "avatar"):
        if payload.get(key):
            payload[key] = normalize_cover_url(str(payload.get(key) or "").strip())
    return payload


def normalize_alias_list(value: object) -> list[str]:
    raw_items = value if isinstance(value, list) else re.split(r"[,，、\n]+", str(value or ""))
    aliases: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item or "").strip()
        key = normalized_person_name(text)
        if not text or not key or key in seen:
            continue
        seen.add(key)
        aliases.append(text)
    return aliases


def bad_actress_name(value: object) -> bool:
    text = str(value or "").strip().lower()
    return not text or "404" in text or "页面未找到" in text or "頁面未找到" in text or "page not found" in text


def actress_lookup_name(actress: dict[str, Any]) -> str:
    name = str(actress.get("name") or "").strip()
    if name and not bad_actress_name(name):
        return name
    dmm_name = str(actress.get("dmm_name") or "").strip()
    if dmm_name and not bad_actress_name(dmm_name):
        return dmm_name
    return str(actress.get("id") or "").strip()


def normalized_person_name(value: object) -> str:
    return re.sub(r"[\s・･._\\-]+", "", str(value or "").strip().lower())


def person_name_aliases(value: object) -> set[str]:
    text = str(value or "").strip()
    if not text:
        return set()
    aliases = {text}
    for match in re.finditer(r"[（(]([^（）()]+)[）)]", text):
        aliases.add(match.group(1).strip())
    aliases.add(re.sub(r"[（(].*?[）)]", "", text).strip())
    parts = re.split(r"\s*[、,/|]\s*", text)
    aliases.update(part.strip() for part in parts if part.strip())
    return {normalized for alias in aliases if (normalized := normalized_person_name(alias))}


def actress_aliases(actress: dict[str, Any]) -> set[str]:
    aliases: set[str] = set()
    for key in ("name", "dmm_name", "source_actress_name", "id"):
        value = str(actress.get(key) or "").strip()
        if value and not bad_actress_name(value):
            aliases.update(person_name_aliases(value))
    return aliases


def actor_matches_actress(actor: dict[str, Any], targets: set[str]) -> bool:
    if not targets:
        return False
    aliases: set[str] = set()
    for key in ("name", "dmm_name", "value"):
        aliases.update(person_name_aliases(actor.get(key) if isinstance(actor, dict) else actor))
    return bool(aliases & targets)


def av_matches_actress(av: dict[str, Any], actress: dict[str, Any]) -> bool:
    targets = actress_aliases(actress)
    if not targets:
        return True
    actors = normalize_actor_items(av.get("actors") or av.get("actresses") or av.get("actress"))
    if actors:
        return any(actor_matches_actress(actor, targets) for actor in actors)
    title_key = normalized_person_name(av.get("title"))
    return any(target and target in title_key for target in targets)


def dmm_actress_queries(actress: dict[str, Any]) -> list[str]:
    values = [
        actress.get("dmm_name"),
        actress.get("name"),
        actress_lookup_name(actress),
        actress.get("id"),
    ]
    queries: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or bad_actress_name(text):
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        queries.append(text)
    return queries


def estimate_actor_count_from_title(title: object) -> int:
    text = str(title or "")
    counts: list[int] = []
    for match in re.finditer(r"(?<!\d)(\d{1,3})\s*(?:人|名)", text):
        try:
            counts.append(int(match.group(1)))
        except ValueError:
            continue
    multi_tokens = (
        "BEST",
        "ベスト",
        "総集編",
        "総集",
        "合集",
        "合辑",
        "オールスター",
        "ハーレム",
        "大乱交",
        "乱交",
        "複数話",
        "多人",
        "共演",
        "全員",
        "スペシャルコラボ",
        "コラボ",
        "集めました",
        "まとめ",
        "厳選",
        "COLLECTION",
        "コレクション",
        "タイトル",
        "連発",
    )
    if any(token.lower() in text.lower() for token in multi_tokens):
        counts.append(GLOBAL_MAX_COACTORS + 1)
    return max(counts) if counts else 0


def actor_count_for_limit(av: dict[str, Any], actors: list[dict[str, str]]) -> int:
    return max(len(actors), estimate_actor_count_from_title(av.get("title")))


def actor_count_from_summary(av: dict[str, Any]) -> int:
    actors = normalize_actor_items(av.get("actors") or av.get("actresses") or av.get("actress"))
    return actor_count_for_limit(av, actors)
