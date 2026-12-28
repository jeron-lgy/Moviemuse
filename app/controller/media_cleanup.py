"""Build the exact work list shown before a destructive action. Never infer ownership from a title."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from pathlib import Path

from .catalog import canonical_av_id
from .media_clients import Refused, check
from .media_recycle import describe, fingerprint, inside, related, stamp, straight
from .postprocessing import standard
from .postprocessing.playback_metadata import MetadataConflict, check_number
from .postprocess_service import TERMINAL_TASK_STATUSES
from .scanner import VIDEO_EXTS, in_recycle_dir
from .subscriptions import resident


def task_paths(task):
    return {task[key] for key in ("input_path", "output_path", "supersede_path") if task.get(key)}


def queued_on_survivor(task, retained):
    """Only duplicate cleanup may ignore a number-only match. Always check paths separately."""
    if not retained or task.get("supersede_path"):
        return False
    if task["status"] in {"downloading", "mteam_searching", "mteam_not_found"}:
        return not task_paths(task) or task_paths(task).issubset(retained)
    return task["status"] in {"ready_to_run", "waiting_worker"} and task.get("input_path") in retained


def finished(jobs):
    by_path = defaultdict(list)
    for job in jobs:
        if job["phase"] == "done":
            slot, work = standard.paths(job)
            by_path[str(slot.target)].append((job, slot.source, work))
    return by_path


def ownership(path, recorded):
    current = stamp(path)
    # shfs can reassign inode numbers. Check stable evidence from the publication receipt.
    check(recorded.get("mtime_ns") == current["mtime"] and recorded.get("size") == current["size"],
          "文件与入库记录不一致")


class Inventory:
    def __init__(self, services, roots, trash, client):
        self.roots, self.trash, self.client = roots, trash, client
        self.torrents = client.torrents()
        self.managed = defaultdict(set)
        for h, t in self.torrents.items():
            if t.get("content_path"):
                self.managed[Path(t["content_path"])].add(h)
        self.playing = client.playing()
        self.jobs = resident.jobs()
        self.standard = finished(self.jobs)
        self.tasks = services.postprocess().list_tasks(limit=None)
        self.subs = services.subscriptions().get_subscribed_av()
        self.blocks = services.subscriptions().download_exclusions()

    def linked_seeds(self, target):
        info = stamp(target)
        if info["links"] < 2 or not info["inode"]:
            return []
        matches = []
        for path, hashes in self.managed.items():
            if not inside(path, self.roots) or path.suffix.lower() not in VIDEO_EXTS:
                continue
            try:
                if path.samefile(target):
                    matches.extend((digest, str(path)) for digest in hashes)
            except FileNotFoundError:
                continue
        return matches

    def plan(self, card, mode, block, *, survivors=()):
        check(mode in {"playback", "source", "all"}, "请选择清理范围")
        target, av = Path(card["path"]), card["av"]
        ids = set(card["ids"])
        pending = bool(card.get("pending"))
        check(not self.playing.intersection(ids), "影片正在播放")
        check(not block or av, "无法识别番号，请取消不再下载")
        check(inside(target, self.roots) and not inside(target, [self.trash]) and not in_recycle_dir(target)
              and target.suffix.lower() in VIDEO_EXTS, "播放文件超出范围")
        straight(target)
        if pending:
            check(not card.get("blocked"), "播放关联有冲突，请先核实条目与原片")
            check(mode == "all" and not target.exists() and target.parent.parent.is_dir()
                  and ids and all(self.client.missing(self.client.user(), key) for key in ids),
                  "请重新同步 Jellyfin 删除记录")
        else:
            check(target.is_file(), "播放文件已不存在")
        numbers = {canonical_av_id(av)}
        if survivors:
            numbers.add(canonical_av_id(card.get("number")))
        numbers.discard("")
        check(not any(j["phase"] not in resident.TERMINAL and canonical_av_id(j["av"]) in numbers for j in self.jobs),
              "仍有在途任务，暂不可清理")
        rows = [r for r in self.subs if r.get("jellyfin_path") == str(target)]
        check(len(rows) <= 1, "多个订阅使用同一播放文件")
        sub = rows[0] if rows else {}
        if sub:
            check(canonical_av_id(sub["id"]) == canonical_av_id(av) and
                  (not sub.get("jellyfin_item_id") or sub["jellyfin_item_id"] in ids),
                  "订阅与播放条目不一致，先核对入库")
            check((sub.get("wash") or {}).get("status") in (None,"","completed","expired","failed","cancelled"),
                  "存在进行中的洗版")
        jobs = self.standard.get(str(target), [])
        digest, source, work = "", None, None
        if jobs:
            matches = [j for j in jobs if not sub or j[0]["hash"] == sub.get("qb_hash")]
            check(len(matches) == 1, "历史版本归属不明确")
            job, source, work = matches[0]
            digest = job["hash"]
            record = job["record"]
            check(job["av"] == av and record["hash"] == digest and record["path"] == str(target)
                  and record["source"] == str(source), "标准库入库记录不匹配")
            try:
                check_number(target)
            except MetadataConflict as exc:
                raise Refused(str(exc)) from exc
            if not pending:
                ownership(target, job["change"]["product"])
            if mode != "playback":
                ownership(source, record["identity"])
                if work.exists():
                    check(stamp(work)["size"] == job["product_size"] and
                          (pending or fingerprint(target) == fingerprint(work)), "工作副本已变化")
        elif mode != "playback":
            direct = [h for h,t in self.torrents.items() if t.get("content_path") == str(target)]
            bindings = {(t["torrent_hash"], t["input_path"]) for t in self.tasks
                        if t.get("output_path") == str(target) and t["status"] == "completed"
                        and t.get("torrent_hash") and t.get("input_path") and t.get("av_id") == av}
            if pending and card.get("original"):
                bindings.add((card["hash"], card["original"]))
            if not direct and not pending:
                bindings.update(self.linked_seeds(target))
            if direct:
                check(len(direct) == 1 and not pending and mode == "all", "该文件同时用于做种")
                digest, source = direct[0], target
            elif bindings:
                check(len(bindings) == 1, "多个原片关联，需先核对")
                digest, original = bindings.pop()
                source = Path(original)
            check(not sub.get("qb_hash") or sub["qb_hash"] == digest, "原种绑定无法确认，允许仅移除播放版")
            check(not pending or digest, "无法验证原片与种子")
        if pending:
            check(digest == card["hash"], "删除后种子绑定已变更")
            if card.get("identity"):
                current = stamp(source)
                check(str(source) == card["original"] and card["identity"] == [
                    current[k] for k in ("size", "mtime", "device", "inode")
                ], "原片身份已变化，请手动核实")
        seed = None
        videos = {}
        if mode != "source" and not pending:
            videos[target] = "播放版"
        if mode != "playback" and source:
            check(inside(source, self.roots) and not inside(source, [self.trash]) and not in_recycle_dir(source) and
                  source.suffix.lower() in VIDEO_EXTS and (source != target or mode == "all"),
                  "原片不在可管理位置")
            straight(source)
            seed = self.client.verify(digest, source, self.torrents)
            videos[source] = "做种原片"
            if work and work.exists():
                videos[work] = "转码副本"
        check(videos and (mode != "source" or seed), "没有独立且可核实的原片")
        files = {}
        for video, role in videos.items():
            check(inside(video, self.roots) and not inside(video, [self.trash]), "路径超出媒体目录")
            for p, label in related(video, role):
                files[p] = describe(p, label)
        if pending and target.parent.is_dir() and jobs:
            for p, label in related(target, "播放版"):
                if p != target:
                    files[p] = describe(p, label)
        if jobs and mode == "all":
            owner = target.parent / ".moviemuse-owner"
            if owner.exists():
                info = describe(owner, "标准库归属标记")
                check(info["size"] == 32 and owner.read_text("ascii") == record.get("owner"), "目录归属已变化")
                files[owner] = info
        allowed = {digest} if seed else set()
        for p in files:
            check(not any(self.managed.get(folder, set()) - allowed for folder in (p, *p.parents)),
                  "文件仍由其他种子使用，或需选择连同原片清理")
        paths = {str(p) for p in files}
        for row in self.subs:
            if row != sub:
                check(row.get("jellyfin_path") not in paths and not (seed and row.get("qb_hash") == digest),
                      "其他订阅也在使用该文件或种子")
        retained = {p for p, _ in survivors} if mode == "playback" else set()
        for task in self.tasks:
            if task["status"] not in TERMINAL_TASK_STATUSES:
                check(not (task_paths(task) & paths)
                      and not (seed and task.get("torrent_hash") == digest)
                      and not (canonical_av_id(task.get("av_id")) in numbers
                               and not queued_on_survivor(task, retained)), "存在排队或运行中的任务")
        return dict(av=(card.get("number") or av) if survivors else av, path=str(target), pending=pending, mode=mode, seed=seed,
                    subscription=deepcopy(sub or None) if mode == "all" else None,
                    files=list(files.values()), block=bool(block and canonical_av_id(av) not in self.blocks))
