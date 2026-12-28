"""One work per scanned identity. File operations still use individually verified paths."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import time

from .catalog import canonical_av_id
from .library_roles import assign_roles
from .duplicate_evidence import describe_groups, signature
from .media_clients import check
from .media_cleanup import queued_on_survivor, task_paths
from .seed_recovery import progress
from .media_links import key_for, read
from .media_recycle import save_json
from .postprocess_service import TERMINAL_TASK_STATUSES

PREFERENCES = ("subtitle", "resolution", "verified")


def build_groups(cards, scan, tasks, seeds, data, *, torrents=None, roots=()):
    """Attach evidence to live rows, without inferring equivalence from titles alone."""
    scanned = {}
    if scan:
        for f in scan.files:
            for name in (str(f.path), *f.linked_paths):
                scanned[name] = f
    active = set()
    by_number = defaultdict(list)
    for task in tasks:
        if task["status"] not in TERMINAL_TASK_STATUSES:
            active.update(task_paths(task))
            if task.get("av_id"):
                by_number[canonical_av_id(task["av_id"])].append(task)
    ids = Counter(i for row in cards.values() for i in row["ids"])
    works = defaultdict(list)
    for name, row in cards.items():
        base = row.get("physical", name)
        meta = scanned.get(base)
        number = canonical_av_id(row["av"])
        group = "num:" + number.casefold() if number else "path:" + base
        if meta and meta.ignored:
            group = "path:" + base
        elif meta:
            if meta.group_key.startswith("num:") or meta.group_key.startswith(("imdb:", "tmdb:")):
                group = meta.group_key
            elif not number:
                group = meta.group_key if meta.title and meta.year else "path:" + base
        if row.get("pending"):
            group = "missing:" + name
        row["work"] = key_for(group)
        row["size_bytes"] = row["size"]
        row["linked_paths"] = list(row["links"])
        row["roles"] = []
        row["resolution"] = row.get("resolution") or (meta.resolution if meta else "")
        row["subtitle"] = row.get("subtitle") or (meta.subtitle_label if meta and meta.subtitle_kind != "none" else "")
        row["scan_title"] = meta.title if meta else ""
        row["number"] = (meta.catalog_number.upper() if meta and meta.catalog_number else row["av"])
        row["seeding"] = any(str(p) in seeds for p in (Path(name), *Path(name).parents))
        row["busy"] = name in active
        row["shared"] = any(ids[i] > 1 for i in row["ids"])
        works[row["work"]].append(row)

    groups = {}
    for work, entries in works.items():
        for row in entries:
            if row.get("physical", row["path"]) != row["path"]:
                row["work"] = cards[row["physical"]]["work"]
                continue
            grp = groups.setdefault(work, dict(key=work, files=[], kinds=[]))
            grp["files"].append(row)
    duplicate_groups = [g for g in groups.values() if len(g["files"]) > 1]
    if duplicate_groups:
        describe_groups(duplicate_groups, data, tasks)
    for group in groups.values():
        rows = group["files"]
        paths = {r["path"] for r in rows if r["size"] > 0}
        group["version"] = key_for(json.dumps(sorted((r["path"], r.get("stamp"), sorted(r["links"])) for r in rows)))
        for row in rows:
            siblings = paths - {row["path"]}
            numbers = {canonical_av_id(row[k]) for k in ("av", "number")}
            relevant = [t for code in numbers for t in by_number.get(code, ())]
            if row["busy"]:
                row["busy_reason"] = "任务直接引用该路径"
            elif any(not queued_on_survivor(t, siblings) for t in relevant):
                row.update(busy=True, busy_reason="关联任务正在处理或路径待确认")
            elif any(not task_paths(t) for t in relevant):
                row["roles"].append("同番号搜种或下载中 · 无路径占用")
            row["versions"] = len(rows)
            row["version"] = group["version"]
            row["kinds"] = group["kinds"]
        if len(rows) > 1:
            assign_roles(group, tasks, torrents or {}, roots)
        for row in rows:
            row["protected"] = protection(row)
            for alias in row["links"]:
                if alias in cards:
                    cards[alias].update(version=group["version"], kinds=group["kinds"], versions=len(rows))
    return groups


def protection(row):
    if "parts" in row["kinds"]:
        return "疑似分段或特典，保留整组"
    if row.get("recovering"):
        return "种子恢复待校验"
    if row["busy"]:
        return "任务占用"
    if row["seeding"]:
        return "做种路径"
    if row["shared"] or row["links"] or row.get("nlink", 1) > 1:
        return "共用条目或硬链接"
    if row.get("playback_role") == "playback":
        return "保留关联播放版"
    if (row.get("standard") or row.get("original") or "任务原片" in row["roles"]
            or (row.get("history") and row.get("playback_role") != "archived")):
        return "关联原片或转码记录"
    return ""


def check_version(row):
    check(row.get("stamp") and signature(Path(row["path"])) == row["stamp"],
          "文件已变化，请重新同步媒体库")


def duplicate_guard(group, card, chosen, versions, remembered):
    check(group and len(group["files"]) > 1 and card["key"] in {r["key"] for r in group["files"]},
          "重复组已变化")
    check(group["version"] == versions.get(group["key"]), "版本已变化，请刷新")
    check(not remembered, "已在保留名单，请先解除")
    check(not card["protected"], card["protected"])
    check_version(card)
    keep = [r for r in group["files"] if r["key"] not in chosen and r["size"] > 0]
    check(keep, "每组至少保留一个非空版本")
    for row in keep:
        check_version(row)
    return [(r["path"], r["stamp"]) for r in keep]


def validate_survivors(survivors):
    for name, saved in survivors:
        check(signature(Path(name)) == saved, "保留版本已变化，已跳过")


class Organization:
    def __init__(self, data):
        self.path = data / "library-organization.json"
        self.state = read(self.path)
        self.keep = self.state.setdefault("keep", {})
        self.history = self.state.setdefault("history", [])

    def record(self, action, label, count=1):
        self.history.insert(0, dict(action=action, label=label, count=count, at=time.time()))
        del self.history[1000:]
        save_json(self.path, self.state)

    def remembered(self, group):
        return self.keep.get(group["key"], {}).get("version") == group["version"]

    def result(self, groups, journals):
        events = list(self.history)
        for row in journals:
            for event in row.get("events") or [dict(state=row["state"], at=row["created"])]:
                events.append(dict(action=event["state"], record_key=row["key"], at=event["at"], label=row["av"] or row["path"],
                                   path=row["path"], count=len(row["files"]), automatic=row.get("automatic", False),
                                   seed=bool(row["seed"]), hash=(row["seed"] or {}).get("hash"), mode=row["mode"],
                                   previous_versions=row.get("previous_versions", []),
                                   verification=progress(row) if event["state"] == "restored" else None))
        return dict(preference=self.state.get("preference", "subtitle"),
                    remembered=[dict(row, key=k, valid=k in groups and self.remembered(groups[k]))
                                for k,row in self.keep.items()],
                    events=sorted(events,key=lambda e:-e["at"]))

    def change(self, payload, groups, subs):
        op = payload.get("action")
        if op == "preference":
            value = payload.get("value")
            check(value in PREFERENCES, "请选择保留偏好")
            self.state["preference"] = value
            self.record(op, value)
            return 1
        keys = payload.get("keys")
        check(isinstance(keys,list) and keys and all(isinstance(i,str) for i in keys), "请先选择影片")
        keys = list(dict.fromkeys(keys))
        if op == "forget":
            for k in keys:
                check(k in self.keep, "记录已变化")
            labels = [self.keep.pop(k)["label"] for k in keys]
        else:
            check(all(k in groups for k in keys), "选择已失效，请同步")
            selected = [groups[k] for k in keys]
            labels = [g["files"][0]["number"] or Path(g["files"][0]["path"]).stem for g in selected]
            if op == "remember":
                for label, g in zip(labels, selected):
                    check(len(g["files"]) > 1 and (payload.get("versions") or {}).get(g["key"]) == g["version"],
                          "版本已变化，请重新选择")
                    for row in g["files"]:
                        check_version(row)
                    self.keep[g["key"]] = dict(version=g["version"], label=label, count=len(g["files"]), at=time.time())
            elif op == "block":
                numbers = {canonical_av_id(g["files"][0]["av"]) for g in selected}
                check("" not in numbers, "有影片缺少可核实的番号，请取消选择")
                labels = sorted(numbers)
                subs.exclude_downloads(labels)
            else:
                check(False, "未知整理操作")
        self.record(op, "、".join(labels), len(labels))
        return len(labels)
