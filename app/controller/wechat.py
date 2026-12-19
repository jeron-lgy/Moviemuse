"""WeCom callback decoding, session state and search result formatting."""

from __future__ import annotations

import base64
import hashlib
import re
import struct
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any

from .catalog import canonical_av_id
from .subscription_status import subscription_is_in_library
from .torrents import contains_any, mteam_item_text, mteam_size_mb


wechat_session_lock = threading.RLock()
wechat_sessions: dict[str, dict[str, Any]] = {}
wechat_action_dedupe_lock = threading.RLock()
wechat_action_dedupe: dict[str, float] = {}


def wechat_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    raw = "".join(sorted([token, timestamp, nonce, encrypt]))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def wechat_aes_key(aes_key: str) -> bytes:
    key = str(aes_key or "").strip()
    if len(key) != 43:
        raise RuntimeError("企业微信 EncodingAESKey 必须为 43 位")
    return base64.b64decode(key + "=")


def wechat_decrypt_message(config: dict[str, Any], encrypt: str) -> str:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception as exc:
        raise RuntimeError("缺少 cryptography 依赖，无法解密企业微信回调") from exc
    key = wechat_aes_key(str(config.get("aes_key") or ""))
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    decryptor = cipher.decryptor()
    padded = decryptor.update(base64.b64decode(encrypt)) + decryptor.finalize()
    pad = padded[-1]
    if pad < 1 or pad > 32:
        raise RuntimeError("企业微信回调解密 padding 无效")
    plain = padded[:-pad]
    if len(plain) < 20:
        raise RuntimeError("企业微信回调解密内容无效")
    msg_len = struct.unpack("!I", plain[16:20])[0]
    xml_bytes = plain[20:20 + msg_len]
    receive_id = plain[20 + msg_len:].decode("utf-8", errors="ignore")
    corp_id = str(config.get("corp_id") or "")
    if corp_id and receive_id and receive_id != corp_id:
        raise RuntimeError("企业微信回调 CorpID 不匹配")
    return xml_bytes.decode("utf-8")


def parse_xml_payload(xml_text: str) -> dict[str, str]:
    root = ET.fromstring(xml_text)
    return {child.tag: str(child.text or "") for child in root}


def wechat_session_key(user_id: str) -> str:
    return str(user_id or "").strip() or "unknown"


def update_wechat_session(user_id: str, **values: Any) -> None:
    key = wechat_session_key(user_id)
    with wechat_session_lock:
        session = wechat_sessions.setdefault(key, {})
        session.update(values)
        session["updated_at"] = time.time()


def get_wechat_session(user_id: str) -> dict[str, Any]:
    key = wechat_session_key(user_id)
    with wechat_session_lock:
        session = dict(wechat_sessions.get(key) or {})
    if session and time.time() - float(session.get("updated_at") or 0) < 3600:
        return session
    return {}


def summarize_search_result(item: dict[str, Any], kind: str) -> str:
    if kind == "actress":
        return (
            f"找到女优：{item.get('name') or item.get('id')}\n"
            f"最新番号：{item.get('latest_av_id') or item.get('latest', {}).get('id') or '-'}\n"
            f"最新标题：{item.get('latest_title') or item.get('latest', {}).get('title') or '-'}\n\n"
            "点击菜单“刷新女优最新”可订阅该女优并刷新未发售番号。"
        )
    return (
        f"找到番号：{item.get('id')}\n"
        f"标题：{item.get('title') or '-'}\n"
        f"日期：{item.get('date') or item.get('release_date') or '-'}\n\n"
        "发送番号会搜索 MTeam；回复数字可选择种子下载。也可以直接回复：订阅 番号"
    )


def wechat_download_stats(download_result: dict[str, Any] | None, subscription: dict[str, Any] | None = None) -> dict[str, int]:
    result = download_result if isinstance(download_result, dict) else {}
    subscription = subscription if isinstance(subscription, dict) else {}
    status = str(result.get("status") or "")
    pushed = 1 if status in {"ok", "exists", "sent"} else 0
    completed = 1 if subscription_is_in_library(subscription) else 0
    predownload = 1 if str(subscription.get("subscription_mode") or "") == "predownload" and pushed else 0
    return {"pushed": pushed, "completed": completed, "predownload": predownload}


def format_wechat_subscription_stats(stats: dict[str, int], *, prefix: str = "订阅下载任务完成") -> str:
    return (
        f"{prefix}\n"
        f"推送番号下载：{int(stats.get('pushed') or 0)} 个\n"
        f"已入库订阅：{int(stats.get('completed') or 0)} 个\n"
        f"完成预下载：{int(stats.get('predownload') or 0)} 个"
    )


def merge_wechat_stats(items: list[dict[str, int]]) -> dict[str, int]:
    return {
        "pushed": sum(int(item.get("pushed") or 0) for item in items),
        "completed": sum(int(item.get("completed") or 0) for item in items),
        "predownload": sum(int(item.get("predownload") or 0) for item in items),
    }


def reserve_wechat_action(user_id: str, action: str, ttl: float = 30) -> bool:
    key = f"{wechat_session_key(user_id)}:{action}"
    now = time.time()
    with wechat_action_dedupe_lock:
        for old_key, old_ts in list(wechat_action_dedupe.items()):
            if now - old_ts > 300:
                wechat_action_dedupe.pop(old_key, None)
        last = float(wechat_action_dedupe.get(key) or 0)
        if now - last < ttl:
            return False
        wechat_action_dedupe[key] = now
        return True


def wechat_numeric_choice(text: str) -> int | None:
    match = re.fullmatch(r"(?:下载|选择)?\s*(\d{1,2})", str(text or "").strip(), re.I)
    if not match:
        return None
    return int(match.group(1))


def likely_av_id_query(text: str) -> str:
    normalized = canonical_av_id(text)
    if re.fullmatch(r"[A-Z]{2,}-\d{2,}[A-Z]?", normalized):
        return normalized
    return ""


def mteam_candidate_score(query: str, item: dict[str, Any]) -> float:
    title = str(item.get("title") or "").lower()
    haystack = mteam_item_text(item)
    normalized = canonical_av_id(query).lower()
    score = 0.0
    if normalized and normalized in title:
        score += 100
    if contains_any(haystack, ("免费", "免費", "free", "freeleech")):
        score += 20
    if contains_any(haystack, ("中字", "中文", "字幕", "chinese", "chs", "cht", "sub")):
        score += 10
    if contains_any(haystack, ("uhd", "4k", "2160", "2160p")):
        score += 4
    score += min(mteam_size_mb(item.get("size")) / 1024, 20)
    return score


def sorted_mteam_candidates(query: str, torrents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = [(index, item) for index, item in enumerate(torrents) if isinstance(item, dict)]
    indexed.sort(key=lambda pair: (-mteam_candidate_score(query, pair[1]), pair[0]))
    return [item for _, item in indexed]


def compact_wechat_text(value: Any, limit: int = 72) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def format_wechat_mteam_size(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str) and re.search(r"[kmgt]b$", value.strip(), re.I):
        return value.strip()
    size_mb = mteam_size_mb(value)
    if not size_mb:
        return str(value)
    if size_mb >= 1024 * 1024:
        return f"{size_mb / 1024 / 1024:.1f} TB"
    if size_mb >= 1024:
        return f"{size_mb / 1024:.1f} GB"
    return f"{size_mb:.0f} MB"


def format_wechat_mteam_candidates(query: str, torrents: list[dict[str, Any]], *, limit: int = 8) -> str:
    visible = torrents[:limit]
    if not visible:
        return f"MTeam 没有找到资源：{query}"
    lines = [
        f"MTeam 搜索结果：{query}",
        "回复数字选择种子下载，例如：1",
    ]
    for index, item in enumerate(visible, 1):
        title = compact_wechat_text(item.get("title") or item.get("id") or "未命名种子")
        meta: list[str] = []
        size_text = format_wechat_mteam_size(item.get("size"))
        if size_text:
            meta.append(size_text)
        labels = item.get("labels")
        if isinstance(labels, list) and labels:
            meta.append("/".join(compact_wechat_text(label, 10) for label in labels[:3]))
        if item.get("discount"):
            meta.append(compact_wechat_text(item.get("discount"), 12))
        meta_text = f"（{' | '.join(meta)}）" if meta else ""
        lines.append(f"{index}. {title}{meta_text}")
    if len(torrents) > len(visible):
        lines.append(f"仅显示前 {len(visible)} 个，共 {len(torrents)} 个。")
    return "\n".join(lines)
