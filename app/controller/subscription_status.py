"""Public subscription state and display rules."""

from __future__ import annotations

from typing import Any


def subscription_is_in_library(av: dict[str, Any]) -> bool:
    library_status = str(av.get("library_status") or "").lower()
    legacy_status = str(av.get("status") or "").lower()
    has_confirmation = bool(av.get("library_confirmed_at") or av.get("jellyfin_item_id"))
    return has_confirmation and (library_status == "in_library" or legacy_status == "in_library")


def subscription_display_status(av: dict[str, Any]) -> str:
    wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
    if str(wash.get("status") or "").lower() in {"requested", "downloading", "error"}:
        return "washing"
    if subscription_is_in_library(av):
        return "in_library"
    return "subscribing"


def subscription_needs_attention(av: dict[str, Any]) -> bool:
    wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
    return (
        str(av.get("download_status") or "").lower() in {"error", "dedupe_error", "conflict", "failed"}
        or str(wash.get("status") or "").lower() == "error"
    )


def subscription_api_record(av: dict[str, Any]) -> dict[str, Any]:
    payload = dict(av)
    payload["display_status"] = subscription_display_status(av)
    payload["needs_attention"] = subscription_needs_attention(av)
    return payload


LABELS = {"waiting": "等待资源", "downloading": "下载中", "original": "原片可播",
          "library": "已入库", "washing": "洗版中", "review": "待处理"}


def present_subscription(row, job=None, *, enrolled=False, finding=None):
    """Derive one card label. Never persist a presentation decision or infer a live Worker."""
    phase = (job or {}).get("phase")
    active = bool(job and phase not in ("done", "skipped"))
    managed = active or bool(phase == "done" and job.get("hash") and job["hash"] == row.get("qb_hash"))
    standard = managed or bool(enrolled and row.get("standard_available"))
    download = row.get("download_status", "")
    message = str(row.get("download_message") or "")
    wash = (row.get("wash") or {}).get("status")
    progress = row.get("standard_progress") or {}
    tier = (finding or {}).get("tier", "") if not managed else ""
    stage = next((s for s in progress.get("stages", []) if s["key"] == progress.get("active")), {})
    percent = stage.get("percent")
    if "added_torrent_ids" in message or "qBittorrent 添加失败" in message:
        # Do not expose wire replies, hashes or diagnostic payloads on any card.
        row["download_message"] = "qB 添加回执待核对，未重复提交"
    if "媒体文件已可用；" in message:
        row["download_message"] = "已有媒体记录，请核对入库状态"
    if phase == "held":
        key, note = "review", "标准库任务暂停，请到任务中心核对"
    elif active:
        key = ("washing" if job.get("upgrade") else "original" if
               (progress.get("original") or (job.get("record") or {}).get("item")) and
               phase not in ("commit", "indexing", "settling", "confirmed") else
               "waiting" if phase == "checking" else "downloading")
        if phase in ("commit", "indexing", "settling", "confirmed") and key != "washing":
            key, note = "original", "AV1 切换中，等待媒体库确认"
        elif stage:
            note = " · ".join([stage["name"], stage["text"]])
        else:
            note = {"checking": "正在匹配资源", "adding": "正在提交 qB", "confirming": "核对下载回执",
                    "metadata": "等待 Jellyfin 识别", "linking": "正在准备播放路径",
                    "stage": "正在核对原片"}.get(phase, "请在任务中心查看进度")
    elif wash == "error":
        key, note = "review", "洗版异常，原版本保留"
    elif wash in ("requested", "downloading"):
        key, note = "washing", "等待更优资源" if wash == "requested" else "正在获取新版本"
    elif not managed and finding and finding.get("audit_code"):
        key = "library" if finding["audit_code"] == "ok" else "review"
        note = finding["reason"]
    elif tier:
        key = "library" if tier in ("A", "D") and finding.get("playback_verified") else "review"
        note = finding["reason"]
        if tier == "B":
            note = "原条目失效 · 同路径有新条目，待确认"
        elif tier == "C":
            note = "原条目失效 · 已找到其他目录的 AV1，待确认"
        elif tier == "E" and finding.get("qb") in ("conflict", "incomplete"):
            note = "qB 与播放路径冲突" if finding["qb"] == "conflict" else "原 qB 文件缺失或下载未完成"
        if finding.get("previous"):
            note = "上次核对 · " + note
    elif finding and finding["action"] in ("review", "repair"):
        indexed = (finding.get("jellyfin") == "exact" and finding.get("matches") == finding.get("exact") == 1
                   and subscription_is_in_library(row) and (finding["action"] == "repair"
                   or finding.get("code", "").startswith("qb_")))
        key, note = ("library" if indexed else "review"), finding["reason"]
    elif subscription_is_in_library(row):
        key, note = "library", "AV1 · 中文字幕 · 做种源保留" if managed else "历史入库记录"
        if not managed and message == "已核对历史入库，未找到原 qB 哈希":
            note = "播放已确认，未找到原 qB 哈希"
        if not managed and row.get("library_confirmation_source") == "history_manual":
            note = "已手选播放条目，原下载记录保留"
    elif "added_torrent_ids" in message or "qBittorrent 添加失败" in message:
        key, note = "review", "qB 回执待核对，勿重复添加"
    elif subscription_needs_attention(row):
        key, note = "review", "查重未完成" if download == "dedupe_error" else "订阅记录异常，请核对"
    elif download in ("waiting_worker", "downloaded", "processing", "completed") or row.get("jellyfin_path"):
        key, note = "review", "历史媒体记录，待核对入库状态"
    elif download in ("downloading", "torrent_pushed"):
        key, note = "downloading", "等待下载完成"
    else:
        key = "waiting"
        note = ("自动订阅 · " if row.get("standard_auto") else "") + (
            "暂无匹配资源" if download == "not_found" else "等待匹配")
    row["presentation"] = dict(key=key, label=LABELS[key], scope="standard" if standard else "history",
                               note=note, percent=percent if active and type(percent) is int else None)
    if not managed and finding and finding.get("audit_code"):
        row["presentation"].update(audit_code=finding["audit_code"], processing=finding.get("processing"),
                                   needs_transcode=finding.get("needs_transcode"), needs_subtitle=finding.get("needs_subtitle"),
                                   download_evidence=finding.get("qb"), playback_verified=finding.get("playback_verified"))
    if tier:
        row["presentation"].update(tier=tier, download_evidence=finding.get("qb"),
                                   playback_verified=finding.get("playback_verified", False))
    row["needs_attention"] = key == "review"
