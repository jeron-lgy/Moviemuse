"""Resolve standard playback journals once, without turning history into deletion authority."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..shared.transcode_output import output_digest
from .media_clients import Refused, check
from .media_recycle import stamp
from .postprocessing import standard, upgrade_files
from .subscriptions import resident


def finished(jobs):
    by_path = defaultdict(list)
    for job in jobs:
        if job["phase"] == "done":
            try:
                slot, work = standard.paths(job)
            except (KeyError, TypeError, ValueError):
                # Never silently fall back to an unmanaged file on a corrupt receipt.
                # Mark the affected playback names, without opening the recorded paths.
                record, av = job.get("record"), job.get("av")
                names = set()
                if isinstance(record, dict) and isinstance(record.get("path"), str):
                    names.add(record["path"])
                if isinstance(av, str) and standard.STANDARD_LIBRARY_ID.fullmatch(av):
                    names.update(str(standard.ROOT / "library" / av / (av + ext)) for ext in (".mp4", ".mkv"))
                for name in names:
                    by_path[name].append((job, None, None))
            else:
                by_path[str(slot.target)].append((job, slot.source, work))
    return by_path


@lru_cache(maxsize=512)
def _moved_digest(path, device, inode, size, mtime, ctime):
    # A shfs move can change the inode. Only re-read that particular file.
    return output_digest(path)


def ownership(path, recorded, digest=None):
    current = stamp(path)
    check(recorded.get("mtime_ns") == current["mtime"] and recorded.get("size") == current["size"],
          "文件与入库记录不一致")
    if digest and recorded.get("inode") and any(current[k] != recorded.get(k) for k in ("device", "inode")):
        info = path.stat()
        check(_moved_digest(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
              == digest and stamp(path) == current, "文件内容与入库记录不一致")


def seed_state(torrents, digest, source):
    if torrents is None:
        return "unknown"
    torrent = torrents.get(digest)
    if not torrent:
        return "missing"
    if torrent.get("content_path") != str(source):
        return "changed"
    return torrent.get("state") or "unknown"


def _present(path):
    try:
        return stamp(Path(path))["size"] > 0
    except (ValueError, OSError):
        return False


@dataclass(frozen=True)
class Edition:
    job: dict
    source: Path
    work: Path
    version: dict

    @property
    def reference(self):
        return [self.version.get("id", ""), self.job.get("task", ""), self.job["run"], self.job["hash"]]

    def summary(self, torrents, *, old=False):
        job, version = self.job, self.version
        meta = version.get("metadata") or {}
        profile = job.get("verified_profile") or meta.get("release_profile") or {}
        row = dict(id=version.get("id", ""), task=job.get("task", ""), hash=job["hash"],
                   source=str(self.source), seed_state=seed_state(torrents, job["hash"], self.source),
                   height=profile.get("height") or job["record"].get("original_height"),
                   codec=version.get("codec"), at=version.get("activated_at") or job.get("updated"))
        if old:
            subtitle = meta["retained_subtitle"]
            row.update(path=version["path"], video_present=_present(version["path"]),
                       subtitle=subtitle, subtitle_present=_present(subtitle))
        return row


@dataclass(frozen=True)
class Playback:
    current: Edition | None = None
    previous: tuple[Edition, ...] = ()
    problem: str = ""
    stage: str = ""
    task: str = ""

    @property
    def reference(self):
        if not self.current:
            return []
        return [entry.reference for entry in (self.current, *self.previous)]


class PlaybackVersions:
    """Only a connected chain from a unique active version explains multiple receipts."""

    def __init__(self, post, jobs, tasks):
        self.ready = finished(jobs)
        self.inflight = defaultdict(list)
        for job in jobs:
            if job.get("upgrade") and job["phase"] not in resident.TERMINAL:
                self.inflight[job["av"]].append(job)
        self.tasks = {t["id"]: t for t in tasks if t.get("id")}
        self.outputs = defaultdict(set)
        for task in tasks:
            if task.get("status") == "completed" and task.get("output_path") and task.get("input_path"):
                self.outputs[task["output_path"]].add(task.get("id"))
        self.active = defaultdict(list)
        self.retired = set()
        self.by_id = {}
        numbers = {job["av"] for job in jobs if job["phase"] == "done" and job.get("task")}
        versions, self.bindings = post.library_lineage(numbers) if numbers else ([], {})
        for version in versions:
            self.by_id[version["id"]] = version
            if version["status"] == "active":
                self.active[version["av_id"]].append(version)
            elif version["status"] == "superseded":
                self.retired.add(version["av_id"])

    def resolve(self, name, ids, subscriptions, *, missing=False):
        rows = self.ready.get(name)
        if not rows:
            return Playback()
        av = rows[0][0]["av"]
        work = self.inflight[av]
        stage, task = "", ""
        try:
            check(all(src is not None for _, src, _ in rows), "标准库入库路径异常，请核对原任务")
            check(len(work) <= 1, "存在多个进行中的洗版任务")
            if work:
                task = work[0].get("task", "")
                if work[0]["phase"] == "held":
                    return Playback(problem="洗版已暂停，请核对原任务", stage="held", task=task)
                stage = "processing"
                if work[0]["phase"] in {"commit", "indexing", "settling", "confirmed"} or work[0].get("change"):
                    # The rename, SQLite activation, subscription and journal commits are separate.
                    return Playback(stage="switching", task=task)
            active = self.active[av]
            check(len(active) <= 1, "同一影片有多个活动版本")
            if len(rows) == 1 and not rows[0][0].get("upgrade") and not active:
                # Older single-release journals may predate media_versions.
                check(av not in self.retired, "只有历史版本，请核对当前播放关联")
                current, previous = Edition(*rows[0], {}), ()
            else:
                check(active, "找不到唯一活动版本，请核对历史关联")
                current, *previous = self._chain(name, av, rows, active[0])
            if previous:
                known = {entry.job["task"] for entry in (current, *previous)}
                check(self.outputs[name] <= known, "播放位置还关联其他转码任务")
            record = current.job["record"]
            check(not ids or set(ids) == {record["item"]}, "入库条目已变化")
            check(len(subscriptions) <= 1, "多个订阅使用同一播放文件")
            if subscriptions:
                sub = subscriptions[0]
                check(not sub.get("jellyfin_item_id") or sub["jellyfin_item_id"] == record["item"],
                      "订阅与当前播放条目不符")
                if previous:
                    check(sub["id"] == av, "订阅与当前影片编号不符")
                check(not sub.get("qb_hash") or sub["qb_hash"] == current.job["hash"],
                      "订阅与当前版本指向不同种子")
            if not missing:
                change = current.job["change"]
                ownership(Path(name), change["product"], change.get("digest"))
            return Playback(current, tuple(previous), stage=stage, task=task)
        except Refused as exc:
            return Playback(problem=str(exc))
        except (KeyError, TypeError, AttributeError, ValueError, OSError):
            return Playback(problem="版本回执不完整，请核对关联")

    def _chain(self, name, av, rows, active):
        remaining = {job.get("task"): (job, source, work) for job, source, work in rows}
        check(len(remaining) == len(rows), "多个历史关联使用同一任务")
        item, version, newer = None, active, None
        seen_hashes = set()
        while True:
            meta = version["metadata"]
            task_id = meta["task_id"]
            check(task_id in remaining, "版本接替记录缺失或成环")
            job, source, work = remaining.pop(task_id)
            record = job["record"]
            task = self.tasks.get(task_id) or {}
            digest = job["hash"]
            item = item or record["item"]
            check(version["av_id"] == job["av"] == av == task.get("av_id")
                  and task.get("status") == "completed" and not task.get("error_code")
                  and record["item"] == item and record["path"] == name and record["source"] == str(source)
                  and record["hash"] == digest == task.get("torrent_hash") and digest not in seen_hashes
                  and record.get("run", job["run"]) == job["run"]
                  and (meta.get("release_profile") or {}).get("torrent_hash", digest) == digest
                  and self.bindings.get(digest) == (task_id, av)
                  and (not task.get("input_path") or task["input_path"] == str(source))
                  and (not task.get("output_path") or task["output_path"] in {str(work), name})
                  and (not task["data"].get("version_id") or task["data"]["version_id"] == version["id"])
                  and meta.get("output_sha256") == job["change"]["digest"],
                  "任务、版本和原种回执不一致")
            seen_hashes.add(digest)
            if newer is None:
                check(version["path"] == name and not meta.get("successor"), "活动版本播放位置已变化")
            else:
                child = newer.job
                base = child["upgrade"]
                slot, _ = standard.paths(child)
                retained = upgrade_files.retained(slot, child["change"])
                check(version["status"] == "superseded" and meta.get("successor") == newer.version["id"]
                      and (version["path"], meta.get("retained_subtitle")) == (retained["video"], retained["caption"])
                      and base["run"] == job["run"] == child["record"]["upgrade"]
                      and base["hash"] == digest and base["item"] == item
                      and record.get("owner") == child["record"].get("owner")
                      and child["change"]["files"]["video"]["old_digest"] == job["change"]["digest"]
                      and child["change"]["files"]["caption"]["old_digest"] == job["change"]["subtitle_digest"],
                      "历史版本、保留路径或种子记录不一致")
            newer = Edition(job, source, work, version)
            yield newer
            prior = meta.get("previous_id")
            if not prior:
                check(not remaining and not job.get("upgrade") and task["task_type"] != "standard_upgrade",
                      "存在无法确认归属的历史版本")
                return
            check(task["task_type"] == "standard_upgrade" and task["source_version_id"] == prior
                  and job["upgrade"]["version"] == prior and task["data"].get("upgrade") == job["upgrade"]
                  and prior in self.by_id, "洗版前后版本记录不一致")
            version = self.by_id[prior]
