"""One-off release selection. Searches never create tasks or enroll old movies."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time

import httpx
from fastapi import HTTPException

from . import release_policy as policy, resident, trial, upgrades
from .release import archive_source, release_profile
from ..catalog import STANDARD_LIBRARY_ID
from ..postprocess_service import TERMINAL_TASK_STATUSES
from ..postprocessing import standard
from ..postprocessing.standard import require
from ...shared.transcode_output import file_identity

MODES = {"smart": "智能洗版", "chinese": "优先中字", "4k": "优先 4K"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def mode_settings(values, mode):
    require(mode in MODES, "请选择洗版方式")
    preset = {"chinese": "balanced", "4k": "quality"}.get(mode)
    if not preset:
        return values
    return dict(values, preset=preset, order=list(policy.PRESETS[preset][1]))


def check_offer(previous, offered, values, mode, candidate_only):
    if mode == "chinese" and not offered.get("source_chinese"):
        return False, "未标注原生中字"
    if mode == "4k" and (offered.get("height") or 0) < 2160:
        return False, "未达到 4K"
    if previous and (offered.get("torrent_id") == previous.get("torrent_id")
                     or offered.get("torrent_hash") and offered["torrent_hash"] == previous.get("torrent_hash")):
        return False, "与当前资源相同"
    if candidate_only:
        return True, "可独立下载，保留当前播放版"
    return policy.verdict(previous, offered, values)


def decisions_for(row, items, values, previous, mode, candidate_only):
    # Keep the configured filters. Never use first-download fallback to override them.
    decisions = policy.evaluate(dict(row, subscription_mode=""), items, values)
    for d in decisions:
        p = d["profile"]
        if not re.search(r"(?<![A-Z0-9])" + re.escape(row["id"]) + r"(?![A-Z0-9])", p["title"], re.I):
            d.update(allowed=False, reason="完整番号不一致")
        elif not re.fullmatch(r"[0-9]{1,20}", p["torrent_id"]):
            d.update(allowed=False, reason="缺少有效资源编号")
        elif row["id"] in values["protect"]:
            d.update(allowed=False, reason="保护名单内，保留原版")
        elif d["allowed"]:
            d["allowed"], d["reason"] = check_offer(previous, p, values, mode, candidate_only)
    return sorted(decisions, key=lambda d: (not d["allowed"], policy.rank_key(d["profile"], values)))


def _row(services, av):
    return next((r for r in services.subscriptions().get_subscribed_av() if r["id"] == av), {})


def _anchor(row, version, parent, revision):
    return fingerprint([row.get(k) for k in ("id", "subscribed_at", "library_status", "jellyfin_item_id",
                       "jellyfin_path", "qb_hash", "mteam_torrent_id", "mteam_torrent_title", "wash", "filters")]
                       + [version.get("id"), version.get("path"), version.get("metadata", {}).get("output_sha256"),
                          parent.get("run"), parent.get("revision"), revision])


def _parent(history, av):
    return next((j for j in reversed(history) if j["av"] == av and j["phase"] == "done"), {})


def verify_anchor(services, manual):
    av = manual["av"]
    if services.subscriptions().download_blocked(av) is True:
        raise ValueError("已列入不再下载")
    parent = _parent(resident.jobs(), av)
    actual = _anchor(_row(services, av), services.postprocess().active_version(av) or {}, parent,
                     policy.load()["revision"])
    require(actual == manual["anchor"], "影片关联或洗版策略已变化，请重新比较")


def _profile(row, parent, version, post, *, probe):
    """Reconstruct only from this version's own source. Never turn AI subtitles into source Chinese."""
    meta = version.get("metadata") or {}
    profile = meta.get("release_profile")
    if isinstance(profile, dict) and isinstance(profile.get("edition"), str) and type(profile.get("source_chinese")) is bool:
        if policy.tier_name(profile) in policy.TIERS:
            return profile, "原片档案"
    record = parent.get("record") or {}
    matched = bool(parent.get("hash") and row.get("qb_hash") == parent["hash"] == record.get("hash")
                   and parent.get("task") and parent["task"] == meta.get("task_id") and record.get("owner"))
    data = (post.get_task(parent["task"]) or {}).get("data", {}) if matched else {}
    saved = data.get("release_profile")
    if not isinstance(saved, dict):
        saved = {}
    title = row.get("mteam_torrent_title") or data.get("selected_torrent_title") or saved.get("title")
    tid = row.get("mteam_torrent_id") or data.get("selected_torrent_id") or saved.get("torrent_id")
    if not (title or tid or matched):
        return None, "缺少原片档案"
    source = parent.get("source", "") if matched else ""
    profile = release_profile({"title": title, "id": tid}, source)
    if any(other and str(tid) != str(other) for other in (data.get("selected_torrent_id"), saved.get("torrent_id"))):
        return None, "原种子编号冲突"
    if (not source or not parent.get("size") or not record.get("sha256") or not record.get("original_codec")):
        return profile, "历史订阅资料，仅供比较"
    if (isinstance(saved.get("edition"), str) and type(saved.get("source_chinese")) is bool
            and policy.tier_name(saved) in policy.TIERS and saved.get("torrent_id")):
        profile = saved
    original = dict(record)
    if probe and (not original.get("original_height") or not original.get("original_width")):
        # Only inspect an owned, single, fixed standard source. No user-supplied paths.
        try:
            path = standard.paths(parent)[0].source
            if (str(path) == record.get("source") and path.resolve(strict=True) == path
                    and file_identity(path)["size"] == parent.get("size") and path.stat().st_nlink == 1):
                video, = (s for s in standard.run_ffprobe(path)["streams"] if s.get("codec_type") == "video"
                          and not s.get("disposition", {}).get("attached_pic"))
                original.update(original_height=video["height"], original_width=video["width"])
        except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
    profile = archive_source(profile, original, source, parent["size"])
    return profile, "从原订阅、任务和做种记录补充"


def context(services, av, mode, *, probe=True):
    cfg = policy.load()
    values = mode_settings(cfg["settings"], mode)
    post, subs = services.postprocess(), services.subscriptions()
    row = _row(services, av)
    version = post.active_version(av) or {}
    history = resident.jobs()
    parent = _parent(history, av)
    previous, origin = _profile(row, parent, version, post, probe=probe)
    manual = dict(av=av, mode=mode, parent=parent.get("run"), parent_revision=parent.get("revision"),
                  previous=previous, revision=cfg["revision"], candidate_only=False,
                  anchor=_anchor(row, version, parent, cfg["revision"]))
    try:
        require(bool(parent and previous), "缺少托管记录")
        upgrades.parent_binding(post, row, parent, manual=manual)
    except (ValueError, KeyError, TypeError, OSError):
        manual["candidate_only"] = True
    blocked = ""
    if not row or row.get("library_status") != "in_library" or not row.get("jellyfin_item_id"):
        blocked = "未关联已入库订阅，可比较版本，下载前请先核对关联"
    elif subs.download_blocked(av) is True or av in values["protect"]:
        blocked = "影片已受保护或列入不再下载"
    elif origin == "原种子编号冲突":
        blocked = origin
    elif previous and any(previous.get(key) and row.get(field) and str(previous[key]) != str(row[field])
                          for key, field in (("torrent_hash", "qb_hash"), ("torrent_id", "mteam_torrent_id"))):
        blocked = "原种子与当前订阅不一致，请先核对关联"
    elif any(j["av"] == av and j["phase"] not in resident.TERMINAL for j in history):
        blocked = "已有标准库任务，请先查看进度"
    tasks = post.tasks_for_av(av)
    if not blocked and any(t["status"] not in TERMINAL_TASK_STATUSES for t in tasks):
        blocked = "存在未结束的任务，请先在任务中心核对"
    seen = {str(t.get("data", {}).get("selected_torrent_id")) for t in tasks}
    return manual, parent, row or {"id": av}, values, origin, blocked, seen


def _identity(profile):
    # Peer counts can change between search and confirmation. The new count
    # must still meet the threshold, but does not change the release identity.
    return fingerprint({k: v for k, v in profile.items() if k != "seeders"})


def verify_selection(manual, items):
    selected = [item for item in items if str(item.get("id")) == manual["selected"]]
    require(len(selected) == 1 and _identity(release_profile(selected[0])) == manual["identity"],
            "候选版本已变化，请重新比较")
    return selected[0]


def find(services, search, av, mode, *, probe=True):
    manual, parent, row, values, origin, blocked, seen = context(services, av, mode, probe=probe)
    previous = manual["previous"]
    result = search(av, services.system_settings().get(), limit=20)
    if result.get("status") == "error" or not (result.get("connected") or result.get("results")):
        raise HTTPException(502, "资源服务暂不可用，未执行下载")
    rows = []
    for decision in decisions_for(row, result.get("results") or [], values, previous, mode, manual["candidate_only"]):
        p = decision["profile"]
        reason = "已提交过此资源" if p["torrent_id"] in seen else ""
        rows.append(dict(**policy.public_profile(p, values), title=p["title"],
                         reason=reason or decision["reason"], allowed=bool(decision["allowed"] and not reason and not blocked),
                         identity=_identity(p)))
    rows.sort(key=lambda item: not item["allowed"])
    expires = int(time.time()) + 900
    return dict(av=av, mode=mode, previous=policy.public_profile(previous, values), origin=origin,
                blocked=blocked, candidate_only=manual["candidate_only"], results=rows,
                binding=fingerprint([manual, expires]), expires=expires)


def submit(services, client, search, av, mode, payload):
    require(payload.get("confirmed") is True, "请确认本次下载及播放版处理方式")
    expires = payload.get("expires")
    require(type(expires) is int and time.time() < expires <= time.time() + 901, "比较结果已过期，请重新搜索")
    manual, parent, _, _, _, blocked, _ = context(services, av, mode)
    require(not blocked, blocked)
    require(payload.get("binding") == fingerprint([manual, expires]) and payload.get("candidate_only") is manual["candidate_only"],
            "影片或处理方式已变化，请重新比较")
    tid, identity = payload.get("torrent_id"), payload.get("identity")
    require(isinstance(tid, str) and re.fullmatch(r"\d{1,20}", tid)
            and isinstance(identity, str) and re.fullmatch("[a-f0-9]{64}", identity), "请选择有效的候选版本")
    manual.update(selected=tid, identity=identity)
    outcome = upgrades.enqueue(services, client, search, parent, manual=manual)
    require(outcome == "submitted", {
        "busy": "已有任务在处理", "existing": "种子已存在，未重复下载", "removed": "订阅已变化",
        "unavailable": "资源服务不可用", "changed": "影片关联已变化", "keep": "候选已变化或不符合当前策略",
    }.get(outcome, "资源已变化，请重新搜索"))
    return dict(status="submitted", candidate_only=manual["candidate_only"])


def ensure_available():
    if (not resident.enabled() or os.getenv("MOVIEMUSE_ACCEPTANCE") == "1"
            or os.getenv("MOVIEMUSE_SAFE_MODE") == "1"):
        raise HTTPException(409, "当前环境未开放手动洗版")


def watches():
    path = resident.root() / "wash-watches.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


def follow(services, av, mode, enable):
    with trial.LOCK:
        table = watches()
        if enable:
            row = _row(services, av)
            require(row.get("library_status") == "in_library" and row.get("jellyfin_item_id")
                    and services.subscriptions().download_blocked(av) is not True
                    and av not in policy.load()["settings"]["protect"], "请核对订阅或保护名单")
            options = services.subscriptions().get_settings().get("wash") or {}
            days = options.get("expire_days", 90) if options.get("auto_cancel_expired", True) else 0
            table[av] = dict(mode=mode, created=time.time(), subscribed=row.get("subscribed_at"),
                             item=row["jellyfin_item_id"], expires=time.time()+days*86400 if days else 0,
                             status="waiting", checked=0, count=0)
        else:
            table.pop(av, None)
        resident.write(resident.root() / "wash-watches.json", table)
    return {"watch": table.get(av)}


def scan_watches(services, search, minute):
    """Explicit watches only look up releases. They never imply permission to download or replace."""
    ensure_available()
    for av, watch in watches().items():
        if watch.get("minute") == minute:
            continue
        with trial.LOCK:
            table = watches()
            if table.get(av) != watch:
                continue
            row = _row(services, av)
            if not row or row.get("subscribed_at") != watch["subscribed"] or (
                    watch["expires"] and time.time() >= watch["expires"]):
                del table[av]
                resident.write(resident.root() / "wash-watches.json", table)
                continue
            paused = (row.get("jellyfin_item_id") != watch["item"] or row.get("library_status") != "in_library"
                      or av in policy.load()["settings"]["protect"] or services.subscriptions().download_blocked(av))
            wanted = dict(watch, minute=minute, checked=time.time(), status="paused" if paused else "checking")
            table[av] = wanted
            resident.write(resident.root() / "wash-watches.json", table)
        if paused:
            continue
        try:
            result = find(services, search, av, watch["mode"], probe=False)
            count = sum(r["allowed"] for r in result["results"])
            change = dict(count=count, status="paused" if result["blocked"] else "found" if count else "waiting")
        except Exception:
            change = dict(status="retry")
        with trial.LOCK:
            table = watches()
            if table.get(av) == wanted:
                table[av].update(change)
                resident.write(resident.root() / "wash-watches.json", table)


def request(services, client, search, payload):
    ensure_available()
    av = str(payload.get("av") or "").strip().upper()
    mode = payload.get("mode", "smart")
    if not STANDARD_LIBRARY_ID.fullmatch(av) or not isinstance(mode, str) or mode not in MODES:
        raise HTTPException(400, "请核对完整番号和洗版方式")
    try:
        action = payload.get("action")
        if action == "status":
            return dict(watch=watches().get(av), cron=services.subscriptions().get_settings().get("wash_cron"))
        if action == "compare":
            return find(services, search, av, mode)
        if action == "submit":
            return submit(services, client, search, av, mode, payload)
        if action in ("follow", "stop"):
            return follow(services, av, mode, action == "follow")
        raise HTTPException(400, "请选择有效操作")
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        raise HTTPException(502, "外部服务暂不可用。若已提交，请先核对任务进度，避免重复下载") from exc
    except (ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, ValueError) and len(str(exc)) < 80
                            else "原版记录或服务状态已变化，请重新核对") from exc
