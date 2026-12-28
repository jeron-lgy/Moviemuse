"""Suggest a playback version. This module never moves files or updates subscriptions."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .catalog import canonical_av_id
from .library_organization import check_version
from .media_clients import Refused, check
from .media_recycle import related, stamp
from .subscriptions import release_policy
from .subscriptions.release import EDITIONS, release_profile


def strategy_summary(values):
    return dict(name=release_policy.PRESETS[values["preset"]][0], order=values["order"],
                resolution_first=values["preset"] == "quality")


def profile(row):
    # Use the archived source, never a generated subtitle or the name of the AV1 output.
    stored = row.get("source_profile") or {}
    name = Path(row["path"])
    data = release_profile(dict(title=name.stem, standard=row.get("resolution")))
    data.update(size_mb=row["size"] / 2**20, height=row.get("height") or data["height"])
    if stored.get("edition") in EDITIONS:
        data.update(stored)
    else:
        data["source_chinese"] = bool(data["source_chinese"] or row.get("embedded_chinese")
                                      or name.stem.lower().endswith("-c"))
    return data


def auxiliary(row):
    """Only read bounded regular sidecars, never hash the full movie on a button click."""
    path = Path(row["path"])
    result = {}
    for file, _ in related(path, "播放版"):
        if file == path:
            continue
        meta = stamp(file)
        check(meta["links"] == 1 and meta["size"] <= 16 * 2**20, "配套文件过大或存在硬链接")
        with file.open("rb") as stream:
            content = stream.read(meta["size"] + 1)
        check(len(content) == meta["size"] and stamp(file) == meta, "配套文件已变化")
        suffix = file.name[len(path.stem):].lower()
        check(suffix not in result, "配套文件重名")
        result[suffix] = hashlib.sha256(content).digest()
    return result


def protected(row, *, other_resume=False):
    if row.get("protected"):
        return row["protected"]
    if row.get("watched") or (row.get("playProgress") and not other_resume) or row.get("favorite"):
        return "有观看记录或收藏"
    if row.get("subscribed"):
        return "订阅正在引用"
    return ""


def lower_priority(best, other, values):
    """Explain a strict difference in the saved policy. Never retire by path order alone."""
    a, b = (release_policy.classify(p, values) for p in (best, other))
    tier = f'优先级 {b["tier"]} 低于 {a["tier"]}' if a["tier"] < b["tier"] else ""
    if values["preset"] != "quality" and a["tier"] != b["tier"]:
        return tier
    if not a["height"] or not b["height"]:
        return ""
    if a["height"] != b["height"]:
        return "清晰度较低" if a["height"] > b["height"] else ""
    if a["tier"] != b["tier"]:
        return tier
    if a["size_mb"] and b["size_mb"]:
        if values["preset"] == "compact":
            return "同级同清晰度，体积较大" if a["size_mb"] < b["size_mb"] else ""
        if a["size_mb"] > b["size_mb"]:
            return "同级同清晰度，体积较小"
    return ""


def recommendation(group, values, playback, *, remembered=False, unavailable=False):
    rows = group["files"]
    result = dict(best="", drop=[], labels={}, priority={}, message="", review=True)

    def hold(reason, *, review=True):
        return dict(result, message=reason, review=review, preserved=not review)

    if remembered:
        return hold("保留名单内的版本全部保留", review=False)
    if any((r.get("metadata") or {}).get("conflict") for r in rows):
        return hold("NFO 番号与托管影片不一致，请核对播放关联")
    if any(r.get("pending") for r in rows):
        return hold("播放版已移除，保留原片和种子，先核对移除记录")
    excluded = {canonical_av_id(n) for n in values["protect"]}
    if any(canonical_av_id(r.get(k)) in excluded for r in rows for k in ("av", "number")):
        return hold("洗版保护名单内的影片全部保留", review=False)
    if "parts" in group["kinds"]:
        return hold("疑似分段或特典，保留全部分段", review=False)
    if not all(r["size"] for r in rows):
        return hold("存在空文件，请检查存储和目录映射")
    if unavailable:
        return hold("未能核实播放库或做种状态，暂不整理")
    for row in rows:
        check_version(row)
    if len(rows) == 1:
        return hold(rows[0].get("reason") or "仅有一个版本，保留并核对关联")

    sources = {}

    def priority(row):
        source = profile(row)
        sources[row["key"]] = source
        tier = release_policy.classify(source, values)
        result["labels"][row["key"]] = f'{tier["tier"]} · {tier["label"]}'
        # Offline files have no reliable live seed count. Prefer the playback path on ties.
        rank = release_policy.rank_key(source, values)
        location = next((i for i, root in enumerate(playback) if Path(row["path"]).is_relative_to(root)),
                        len(playback))
        return (*rank[:-1], not row.get("standard"), not bool(protected(row)),
                not row.get("subtitle"), location, row["path"])

    ordered = sorted(rows, key=priority)
    first = ordered[0]
    result["best"] = first["key"]
    if "transcode" in group["kinds"]:
        outputs = [r for r in rows if "转码成品" in r.get("roles", [])]
        if len(outputs) != 1 or outputs[0].get("playback_role") != "playback":
            result["best"] = ""
            return hold("转码来源无法唯一核实，保留原片和播放版")
        first, = outputs
        result["best"] = first["key"]
        if len(rows) == 2:
            return hold("做种原片和关联播放版各一份，无多余副本", review=False)
        ordered = [first] + [r for r in ordered if r is not first]
    if any(r.get("blocked") or (r.get("binding") == "历史转码记录" and not r.get("original"))
           or any(s in (r.get("reason") or "") for s in ("不符", "冲突", "已变化", "多个历史", "不可访问"))
           for r in rows if r.get("playback_role") != "archived"):
        return hold("关联待核对，先保留现有文件")
    reasons = []
    warnings = []
    preserved = []
    kept_aux = None
    for row in ordered[1:]:
        identical = bool(first.get("sha256") and first["sha256"] == row.get("sha256")
                         and first["size"] == row["size"])
        protection = protected(row, other_resume=not identical and first.get("playProgress"))
        if protection:
            preserved.append(protection)
            continue
        if not identical:
            number = canonical_av_id(first.get("number"))
            if not number or number != canonical_av_id(row.get("number")):
                reasons.append("无法核实同一番号，暂留")
                continue
            reason = lower_priority(sources[first["key"]], sources[row["key"]], values)
            if not reason:
                reasons.append("优先级相同或清晰度信息不足，暂留")
                continue
            if row.get("playProgress"):
                reason += "，两版续播进度不会合并"
            result["priority"][row["key"]] = reason
            result["drop"].append(row["key"])
            warnings.append(reason)
            continue
        if kept_aux is None:
            kept_aux = auxiliary(first)
        other = auxiliary(row)
        changed = [k for k, digest in other.items() if kept_aux.get(k) != digest]
        subs = [k for k in changed if k.endswith((".srt", ".ass", ".ssa", ".vtt", ".idx", ".sup", ".sub"))]
        if subs:
            warnings.append("独有字幕将另存到保留版，不覆盖现有字幕")
        if len(subs) < len(changed):
            warnings.append("封面或 NFO 不同，回收前核对配套文件")
        result["drop"].append(row["key"])
    if len(result["drop"]) > len(result["priority"]):
        warnings.insert(0, "视频校验一致")
    if result["priority"]:
        warnings.append("按策略选版，视频内容可能不同")
    result.update(review=bool(reasons), preserved=not reasons and not result["drop"],
                  message=" · ".join(dict.fromkeys(reasons + warnings + preserved)))
    return result


def suggest(groups, versions, organization, playback, unavailable, completed=()):
    check(isinstance(versions, dict) and versions, "请先选择影片")
    policy = release_policy.load()
    values = policy["settings"]
    plans = {}
    for key, version in versions.items():
        group = groups.get(key)
        check(group and group["version"] == version, "版本已变化，请重新同步")
        if completed:
            # An earlier confirmed move in this same batch is no longer a live version.
            group = dict(group, files=[r for r in group["files"] if r["key"] not in completed])
            check(group["files"], "没有可保留的版本")
        try:
            plans[key] = recommendation(group, values, playback, remembered=organization.remembered(group),
                                        unavailable=unavailable)
        except (OSError, Refused):
            plans[key] = dict(best="", drop=[], labels={}, review=True, message="文件或配套文件已变化，请核对后再试")
    return dict(strategy=strategy_summary(values), plans=plans)
