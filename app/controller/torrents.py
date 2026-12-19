"""Torrent selection, filtering and bencode helpers."""

from __future__ import annotations

import hashlib
from typing import Any


def summarize_mteam_candidates(torrents: list[dict[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for item in torrents[:limit]:
        summary.append({
            "id": item.get("id", ""),
            "title": item.get("title", ""),
            "labels": item.get("labels", []),
            "smallDescr": item.get("smallDescr", ""),
            "size": item.get("size", ""),
            "seeders": item.get("seeders", ""),
            "standard": item.get("standard", ""),
            "videoCodec": item.get("videoCodec", ""),
        })
    return summary


def choose_mteam_torrent(av_id: str, torrents: list[dict[str, Any]]) -> dict[str, Any]:
    av_lower = av_id.lower()
    for item in torrents:
        if av_lower in str(item.get("title") or "").lower():
            return item
    return torrents[0]


def filter_mteam_results(torrents: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
    if not filters:
        return torrents
    return [item for item in torrents if not mteam_filter_reasons(item, filters)]


def mteam_item_matches_filters(item: dict[str, Any], filters: dict[str, Any]) -> bool:
    return not mteam_filter_reasons(item, filters)


def mteam_filter_reasons(item: dict[str, Any], filters: dict[str, Any]) -> list[dict[str, Any]]:
    if not filters:
        return []
    reasons: list[dict[str, Any]] = []
    haystack = mteam_item_text(item)
    if filters.get("only_chinese") and not contains_any(haystack, ("中字", "中文", "字幕", "chinese", "chs", "cht", "sub")):
        reasons.append({"code": "missing_chinese", "message": "未命中中字/中文/字幕关键词"})
    if filters.get("only_uncensored") and not contains_any(haystack, ("无码", "無碼", "uncensored")):
        reasons.append({"code": "missing_uncensored", "message": "未命中无码关键词"})
    if filters.get("exclude_uncensored") and contains_any(haystack, ("无码", "無碼", "uncensored")):
        reasons.append({"code": "excluded_uncensored", "message": "命中排除的无码关键词"})
    if filters.get("only_free") and not contains_any(haystack, ("免费", "免費", "free", "freeleech")):
        reasons.append({"code": "missing_free", "message": "未命中免费/FreeLeech 关键词"})
    if filters.get("only_uhd") and not contains_any(haystack, ("uhd", "4k", "2160", "2160p")):
        reasons.append({"code": "missing_uhd", "message": "未命中 UHD/4K/2160p 关键词"})
    if filters.get("exclude_uhd") and contains_any(haystack, ("uhd", "4k", "2160", "2160p")):
        reasons.append({"code": "excluded_uhd", "message": "命中排除的 UHD/4K/2160p 关键词"})
    size_mb = mteam_size_mb(item.get("size"))
    min_size = int(filters.get("min_size_mb") or 0)
    max_size = int(filters.get("max_size_mb") or 0)
    if min_size and (not size_mb or size_mb < min_size):
        reasons.append({"code": "size_too_small", "message": f"体积小于 {min_size} MB", "size_mb": size_mb, "min_size_mb": min_size})
    if max_size and size_mb and size_mb > max_size:
        reasons.append({"code": "size_too_large", "message": f"体积大于 {max_size} MB", "size_mb": size_mb, "max_size_mb": max_size})
    return reasons


def mteam_filter_audit(torrents: list[dict[str, Any]], filters: dict[str, Any], limit: int = 20) -> list[dict[str, Any]]:
    audit: list[dict[str, Any]] = []
    for item in torrents[:limit]:
        reasons = mteam_filter_reasons(item, filters)
        row = summarize_mteam_candidates([item], limit=1)[0]
        row["matched"] = not reasons
        row["reasons"] = reasons
        audit.append(row)
    return audit


def mteam_item_text(item: dict[str, Any]) -> str:
    parts = [
        item.get("title", ""),
        item.get("smallDescr", ""),
        item.get("category", ""),
        item.get("discount", ""),
        item.get("standard", ""),
        item.get("medium", ""),
        item.get("videoCodec", ""),
        item.get("source", ""),
    ]
    labels = item.get("labels") or []
    if isinstance(labels, list):
        parts.extend(str(label) for label in labels)
    return " ".join(str(part) for part in parts if part).lower()


def contains_any(text: str, needles: tuple[str, ...]) -> bool:
    return any(needle.lower() in text for needle in needles)


def mteam_size_mb(value: Any) -> float:
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1024 / 1024 if number > 1024 * 1024 else number
    raw = str(value).strip().lower()
    try:
        number = float(raw)
        return number / 1024 / 1024 if number > 1024 * 1024 else number
    except ValueError:
        pass
    compact = raw.replace(" ", "")
    for unit, factor in (("tb", 1024 * 1024), ("gb", 1024), ("mb", 1), ("kb", 1 / 1024)):
        if compact.endswith(unit):
            try:
                return float(compact[:-len(unit)]) * factor
            except ValueError:
                return 0.0
    return 0.0


def torrent_info_hash(torrent_bytes: bytes) -> str:
    try:
        parser = BencodeParser(torrent_bytes)
        root = parser.parse()
        if not isinstance(root, dict) or b"info" not in root:
            return ""
        return hashlib.sha1(bencode(root[b"info"])).hexdigest()
    except Exception:
        return ""


class BencodeParser:
    def __init__(self, data: bytes):
        self.data = data
        self.index = 0

    def parse(self) -> Any:
        token = self.data[self.index:self.index + 1]
        if token == b"d":
            self.index += 1
            result: dict[bytes, Any] = {}
            while self.data[self.index:self.index + 1] != b"e":
                key = self.parse()
                result[key] = self.parse()
            self.index += 1
            return result
        if token == b"l":
            self.index += 1
            result: list[Any] = []
            while self.data[self.index:self.index + 1] != b"e":
                result.append(self.parse())
            self.index += 1
            return result
        if token == b"i":
            self.index += 1
            end = self.data.index(b"e", self.index)
            value = int(self.data[self.index:end])
            self.index = end + 1
            return value
        sep = self.data.index(b":", self.index)
        length = int(self.data[self.index:sep])
        self.index = sep + 1
        value = self.data[self.index:self.index + length]
        self.index += length
        return value


def bencode(value: Any) -> bytes:
    if isinstance(value, dict):
        return b"d" + b"".join(bencode(key) + bencode(value[key]) for key in sorted(value)) + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode("ascii") + b":" + value
    raw = str(value).encode("utf-8")
    return str(len(raw)).encode("ascii") + b":" + raw
