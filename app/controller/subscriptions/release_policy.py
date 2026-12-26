"""One source ordering for new titles, dry runs and opt-in future upgrades."""
from __future__ import annotations

import json
import re
from uuid import uuid4

from fastapi import HTTPException

from .release import EDITIONS, DEFAULT_STRATEGY, release_profile
from ..catalog import STANDARD_LIBRARY_ID as CODE
from ..torrents import mteam_filter_reasons

TIERS = tuple(label + suffix for label in EDITIONS for suffix in ("中字", ""))
PRESETS = {
    "smart": (DEFAULT_STRATEGY, TIERS),
    "balanced": ("均衡追新", TIERS[::2] + TIERS[1::2]),
    "quality": ("清晰度优先", TIERS),
    "compact": ("节省空间", TIERS[::2] + TIERS[1::2]),
    "custom": ("自定义", TIERS),
}
DEFAULTS = dict(preset="smart", order=list(TIERS), automatic=False, protect=[],
                keep_chinese=True, higher_resolution=True, prefer_seeders=False, minimum_seeders=1)


def validate(values):
    if not isinstance(values, dict) or set(values) - set(DEFAULTS):
        raise ValueError("策略字段无效")
    result = {**DEFAULTS, **values}
    key = result["preset"]
    if not isinstance(key, str) or key not in PRESETS:
        raise ValueError("未知洗版策略")
    if any(type(result[k]) is not bool for k in ("automatic","keep_chinese","higher_resolution","prefer_seeders")):
        raise ValueError("策略开关格式不正确")
    if type(result["minimum_seeders"]) is not int or not 1 <= result["minimum_seeders"] <= 100000:
        raise ValueError("最低做种人数必须为正整数")
    order = result["order"]
    if (not isinstance(order, list) or len(order) != len(TIERS)
            or any(not isinstance(x, str) for x in order) or set(order) != set(TIERS)):
        raise ValueError("请保留全部十个版本阶梯，每个阶梯只能出现一次")
    result["order"] = list(order if key == "custom" else PRESETS[key][1])
    protected = result["protect"]
    if (not isinstance(protected, list) or len(protected) > 2000
            or any(not isinstance(code, str) or not CODE.fullmatch(code.strip().upper()) for code in protected)):
        raise ValueError("保护名单需要完整番号")
    result["protect"] = sorted(set(code.strip().upper() for code in protected))
    return result


def load():
    from . import resident
    if resident.enabled():
        path = resident.root() / "release-policy.json"
        if path.exists():
            raw = json.loads(path.read_bytes())
            policy = validate(raw["settings"])
            if not re.fullmatch("[0-9a-f]{32}",raw["revision"]) or (
                    policy["automatic"] and not re.fullmatch("[0-9a-f]{32}",raw["cohort"])):
                raise ValueError("策略记录损坏，暂停选种")
            return dict(raw,settings=policy)
    return dict(settings=validate({}), revision="", cohort="")


def save(payload):
    from . import resident, trial
    if not resident.enabled():
        raise HTTPException(409, "标准库未运行")
    try:
        values = validate(payload.get("settings"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with trial.LOCK:
        old = load()
        if payload.get("revision") != old["revision"]:
            raise HTTPException(409, "策略已变更，请重新加载")
        if values["automatic"] and not old["settings"]["automatic"] and payload.get("confirm_future") is not True:
            raise HTTPException(409, "需要确认仅对后续新订阅自动下载并替换播放版本")
        cohort = (old["cohort"] or uuid4().hex) if values["automatic"] else ""
        resident.write(resident.root() / "release-policy.json",
                       dict(settings=values, revision=uuid4().hex, cohort=cohort))
    return describe()


def describe():
    from . import resident
    cfg = load()
    history = resident.jobs()
    eligible = eligible_jobs(history, cfg)
    return dict(settings=cfg["settings"], revision=cfg["revision"],
                presets=[dict(key=k,name=v[0],order=v[1]) for k,v in PRESETS.items()],
                following=[j["av"] for j in eligible], automatic_subscriptions=resident.automatic(),
                upgrading=[j["av"] for j in history if j.get("upgrade") and j["phase"] not in resident.TERMINAL])


def eligible_jobs(history, config):
    from . import resident
    cohort, values = config["cohort"], config["settings"]
    if not cohort or not values["automatic"]:
        return []
    blocked = {j["av"] for j in history if j["phase"] not in resident.TERMINAL}
    blocked.update(values["protect"])
    latest = {j["av"]:j for j in history if j["phase"] == "done"}
    return [j for j in latest.values() if j["av"] not in blocked and j.get("watch_id") == cohort
            and j.get("final_caption") and j.get("verified_decode") and j.get("record",{}).get("owner")]


def tier_name(profile):
    return profile["edition"] + ("中字" if profile["source_chinese"] else "")


def classify(profile, values):
    name = tier_name(profile)
    return dict(profile, strategy=PRESETS[values["preset"]][0], tier=values["order"].index(name)+1, label=name)


def rank_key(profile, values):
    p = classify(profile, values)
    h = -int(p.get("height") or 0)
    size = float(p.get("size_mb") or 0)
    # Higher picture resolution takes precedence only in the quality preset.
    order = (h,p["tier"]) if values["preset"] == "quality" else (p["tier"],h)
    size = (size if size > 0 else float("inf")) if values["preset"] == "compact" else -size
    peers = -int(p.get("seeders") or 0)
    return (*order, *((peers,size) if values["prefer_seeders"] else (size,peers)), str(p.get("torrent_id","")))


def verdict(previous, offered, values):
    """Return the first decisive rule. A locally generated track never counts as source Chinese."""
    old, new = classify(previous,values), classify(offered,values)
    if not new.get("torrent_id") or new["torrent_id"] == old.get("torrent_id"):
        return False, "相同资源或缺少资源编号"
    if new.get("torrent_hash") and new["torrent_hash"] == old.get("torrent_hash"):
        return False, "同一种子"
    if new.get("source_sha256") and new["source_sha256"] == old.get("source_sha256"):
        return False, "原片内容相同"
    if not new.get("seeders") or new["seeders"] < values["minimum_seeders"]:
        return False, "做种不足"
    if values["keep_chinese"] and old["source_chinese"] and not new["source_chinese"]:
        return False, "保护原生中字"
    old_height = int(old.get("height") or 0)
    height = int(new.get("height") or 0)
    if not height or not old_height:
        return False, "清晰度未知，保留旧版"
    if height < old_height:
        return False, "不降低原片分辨率"
    if values["preset"] == "compact" and old_height >= 2160:
        return False, "节省空间策略已达到 4K"
    if new["tier"] > old["tier"] and not (values["preset"] == "quality" and height > old_height):
        return False, "版本阶梯较低"
    if new["tier"] < old["tier"]:
        return True, f"阶梯提升 · {old['label']} → {new['label']}"
    if height > old_height and values["higher_resolution"]:
        return True, f"清晰度提升 · {old_height}p → {height}p"
    return False, "同级保留旧版，不因体积或做种人数换版"


def public_profile(profile, values):
    if not profile:
        return None
    p = classify(profile,values)
    return {k:p.get(k) for k in ("tier","label","seeders","height","size_mb","source_chinese","torrent_id")}


def evaluate(av, items, values, previous=None, *, upgrade=False):
    """Evaluate only metadata. No torrent downloads, writes or changes to the client."""
    from .trial import matches_title
    decisions = []
    for item in items[:20]:
        profile = release_profile(item)
        reasons = mteam_filter_reasons(item, av.get("filters") or {})
        if not matches_title(av["id"], item):
            ok, reason = False, "番号不一致"
        elif profile["seeders"] < values["minimum_seeders"]:
            ok, reason = False, "做种不足"
        elif not profile["torrent_id"]:
            ok, reason = False, "缺少资源编号"
        elif reasons:
            ok, reason = False, reasons[0]["message"]
        elif not upgrade:
            ok, reason = True, "符合订阅条件"
        elif av["id"] in values["protect"]:
            ok, reason = False, "保护名单内，保留旧版"
        elif not previous:
            ok, reason = False, "无可信原片档案"
        else:
            ok, reason = verdict(previous, profile, values)
        decisions.append(dict(item=item, profile=profile, allowed=ok, reason=reason))
    if not upgrade and av.get("subscription_mode") == "predownload" and not any(d["allowed"] for d in decisions):
        for d in decisions:
            if (matches_title(av["id"],d["item"]) and d["profile"]["torrent_id"]
                    and d["profile"]["seeders"] >= values["minimum_seeders"]):
                d.update(allowed=True, reason="预下载模式回退")
    decisions.sort(key=lambda d:(not d["allowed"], rank_key(d["profile"],values)))
    return decisions


def simulate(services, search, payload):
    """Dry run against one online search or a synthetic release set. Never request .torrent bytes."""
    try:
        values = validate(payload["settings"]) if "settings" in payload else load()["settings"]
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    previous = None
    managed = False
    demo = payload.get("demo") is True
    if demo:
        code = "DEMO-100"
        av = dict(id=code)
        previous = release_profile(dict(title=code+" 1080p", id="initial", size="5 GB",seeders=8))
        items = [dict(id=str(n+1),title=code+" "+label,seeders=peers,size=size) for n,(label,peers,size) in enumerate((
            ("LTX 1080p", 8, "4 GB"), ("破解中字 1080p", 12, "5 GB"), ("4K", 3, "12 GB"),
            ("LTX 中字 720p", 9, "2 GB"), ("LTX 中字 4k",0,"14 GB"), ("1080p",7,"9 GB")))]
    else:
        code = str(payload.get("av") or "").upper().strip()
        if not CODE.fullmatch(code):
            raise HTTPException(400,"请输入完整的单个番号")
        av = next((r for r in services.subscriptions().get_subscribed_av() if r["id"] == code),dict(id=code))
        version = services.postprocess().active_version(code)
        if version:
            previous = (version.get("metadata") or {}).get("release_profile")
        managed = bool(previous and code in describe()["following"])
        try:
            found = search(code,services.system_settings().get(),limit=20)
            if found.get("status") == "error" or (not found.get("results") and not found.get("connected")):
                raise ValueError()
            items = found.get("results") or []
        except Exception as exc:
            raise HTTPException(502,"资源服务暂不可用，本次未执行下载") from exc
    upgrade = bool(previous or av.get("jellyfin_item_id") or av.get("library_status") == "in_library")
    ranked = evaluate(av,items,values,previous,upgrade=upgrade)
    return dict(av=code,demo=demo,managed=managed,upgrade=upgrade,previous=public_profile(previous,values),
                selected=public_profile(ranked[0]["profile"],values) if ranked and ranked[0]["allowed"] else None,
                results=[dict(**public_profile(r["profile"],values),allowed=r["allowed"],reason=r["reason"])
                         for r in ranked])
