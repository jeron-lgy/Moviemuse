"""Review legacy playback references. All external calls are read only."""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath
import re

import httpx

from ..subscription_status import subscription_is_in_library
from . import trial
from .subscription_review import fingerprint

ID = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")
DOWNLOADS = PurePosixPath("/media/study3")
LIBRARY = PurePosixPath("/media/study_h265")
MANAGED = PurePosixPath("/media/moviemuse/library")
ACTIONS = {"align": "A", "rebind": "B", "relocate": "C", "choose": "E"}
QB_NOTES = {"missing": "未找到原 qB 哈希", "conflict": "原 qB 与播放路径冲突",
            "incomplete": "原 qB 任务文件缺失或未完成", "unbound": "未绑定原 qB 任务",
            "bound": "原 qB 路径匹配", "receipt": "有添加回执", "separate": "做种与播放路径独立"}


class Inventory:
    """Keep only exact path, ownership and binding evidence from the configured clients."""
    def __init__(self, torrents, subscriptions, reserved=()):
        self.by_hash = {}
        self.by_path = defaultdict(set)
        self.owners = defaultdict(set)
        self.reserved = set(reserved)
        self.context = None
        for torrent in torrents:
            digest = torrent["hash"].lower()
            for alias in (digest, torrent.get("infohash_v1"), torrent.get("infohash_v2")):
                if not alias or not alias.strip("0"):
                    continue
                alias = alias.lower()
                if alias in self.by_hash and self.by_hash[alias]["hash"] != torrent["hash"]:
                    raise ValueError("下载记录与哈希不唯一")
                self.by_hash[alias] = torrent
            path = torrent.get("content_path")
            if path:
                self.by_path[PurePosixPath(path)].add(digest)
        for row in subscriptions:
            for key in ("jellyfin_item_id", "jellyfin_path", "qb_hash"):
                if value := row.get(key):
                    self.owners[key, value.lower() if key != "jellyfin_path" else value].add(row["id"])

    def downloads(self, name):
        path = PurePosixPath(name)
        return sorted({h for p in (path, *path.parents) for h in self.by_path.get(p, ())})

    def occupied(self, av, item, path, digest):
        reserved = path in self.reserved
        if reserved and self.context:
            reserved = bool(self.context.foreign(av, path, item))
        return bool(reserved or any(
            self.owners.get((key, value), set()) - {av}
            for key, value in (("jellyfin_item_id", item.lower()), ("jellyfin_path", path), ("qb_hash", digest))
            if value))


def local_path(value, av):
    """Only local video paths with an explicit title component may be offered."""
    if not isinstance(value, str) or not value.isprintable() or any(x in value for x in ("\\", "?", "#", "://")):
        return ""
    path = PurePosixPath(value)
    if (path.as_posix() != value or ".." in path.parts or path.suffix.lower() not in {".mp4", ".mkv", ".avi", ".mov"}
            or not any(path.is_relative_to(root) for root in (DOWNLOADS, LIBRARY, MANAGED))
            or not (path.parent.name.upper() == av or trial.matches_title(av, {"title":path.name}))):
        return ""
    return value


def available(client, item_id, source_id, size):
    # A stale Jellyfin database row alone is insufficient. HEAD never starts a transcode.
    try:
        response = client.head(f"/Videos/{item_id}/stream", params={"static":"true", "mediaSourceId":source_id})
        return response.status_code == 200 and response.headers.get("content-length") == str(size)
    except httpx.HTTPError:
        return False


def candidate(client, index, row, item):
    av = row["id"]
    key = item.get("Id") or ""
    path = local_path(item.get("Path"), av)
    sources = item.get("MediaSources") or []
    if not (path and ID.fullmatch(key) and len(sources) == 1 and not item.get("IsFolder")
            and trial.matches_title(av, {"title":item.get("Name") or ""})):
        return None
    source = sources[0]
    media_id = source.get("Id") or ""
    size = source.get("Size")
    streams = source.get("MediaStreams") or []
    video = next((s for s in streams if s.get("Type") == "Video" and not s.get("IsExternal")), {})
    codec = str(video.get("Codec") or "").lower()
    duration = item.get("RunTimeTicks") or 0
    if (not ID.fullmatch(media_id) or source.get("Path") != path or source.get("IsRemote")
            or type(size) is not int or size <= 0 or not re.fullmatch("[a-z0-9_-]{1,20}", codec)
            or type(duration) is not int or duration <= 0):
        return None
    digest = (row.get("qb_hash") or "").lower()
    downloads = index.downloads(path)
    prior = index.by_hash.get(digest) or {}
    matches = prior.get("hash", "").lower() in downloads
    busy = index.occupied(av, key, path, digest)
    readable = available(client, key, media_id, size)
    protected = PurePosixPath(path).is_relative_to(MANAGED)
    own = index.context and path in index.reserved and not busy
    reason = ("受管版本不可改绑" if protected else "存在其他记录占用" if busy else
              "本片任务已关联，保留原记录" if own else
              "无法确认播放文件" if not readable else "")
    data = item.get("UserData") or {}
    proof = dict(item=key, source=media_id, path=path, size=size, name=item["Name"], codec=codec,
                 duration=duration, downloads=downloads, original=matches, busy=busy, readable=readable,
                 date=source.get("ETag") or item.get("Etag", ""))
    option = dict(key=fingerprint([av, proof])[:24], ref=key[:8], path=path, bytes=size, codec=codec,
                  seconds=round(duration / 10_000_000), width=video.get("Width"), height=video.get("Height"),
                  played=bool(data.get("Played")), favorite=bool(data.get("IsFavorite")),
                  position=round((data.get("PlaybackPositionTicks") or 0) / 10_000_000),
                  current=key == row.get("jellyfin_item_id"), same_path=path == row.get("jellyfin_path"),
                  download="original" if matches else "other" if downloads else "none", blocked=reason)
    return option, proof


def inspect(row, finding, hits, index, client, uid, *, has_tasks, tasks_completed=False):
    """Add independent playback evidence without relaxing generic legacy repair permissions."""
    chosen = row.get("library_confirmation_source") == "history_manual"
    if finding["action"] != "review" and not chosen:
        return finding
    av = row["id"]
    old = row.get("jellyfin_item_id") or ""
    path = local_path(row.get("jellyfin_path"), av)
    qb = finding["qb"]
    wash = (row.get("wash") or {}).get("status")
    locked = has_tasks or wash in {"requested", "downloading", "error"}
    seen = {}
    options = []
    for item in sorted(hits, key=lambda i:i.get("Id") or ""):
        pair = candidate(client, index, row, item)
        if pair:
            option, proof = pair
            options.append(option)
            seen[option["key"]] = proof
    ambiguous = (len({v["item"] for v in seen.values()}) != len(options)
                 or len({v["path"] for v in seen.values()}) != len(options))
    if finding["jellyfin"] == "missing" and ID.fullmatch(old):
        # A filtered search or authorization failure must never be treated as a missing ID.
        missing = client.get(f"/Users/{uid}/Items/{old}").status_code == 404
    else:
        missing = False
    unknown = bool(old and (not ID.fullmatch(old) or (finding["jellyfin"] == "missing" and not missing)))
    bound = [o for o in options if o["current"] and o["same_path"]]
    valid = bool(subscription_is_in_library(row) and finding["jellyfin"] == "exact"
                 and len(bound) == 1 and seen[bound[0]["key"]]["readable"])
    only = options[0] if len(options) == len(hits) == 1 else None
    unique = bool(only and not only["blocked"] and only["codec"] == "av1" and only["download"] == "none"
                  and PurePosixPath(only["path"]).parent == LIBRARY / av)
    can_update = not (locked or unknown or ambiguous or finding["receipt"])
    old_downloads = index.downloads(path) if path else []
    data = dict(finding, original_ref=old[:8] if ID.fullmatch(old) else "", original_path=path,
                options=options, qb_note=QB_NOTES[qb], playback_verified=valid, wash=wash or "",
                _targets=seen, _patch=None)

    def result(tier, action, note, target=None):
        data.update(tier=tier, action=action, reason=note)
        if target:
            data["target"] = target["key"]
        data["_proof"] = fingerprint([finding["_proof"], tier, action, options, seen, missing,
                                      old_downloads, locked, ambiguous, uid])
        return data

    if locked:
        if valid and has_tasks and tasks_completed and wash not in {"requested", "downloading", "error"}:
            return result("D", "keep", "后处理任务已完成，保留原播放关联")
        return result("E", "review", "关联任务或洗版仍需核对，禁止改绑")
    if valid and chosen:
        return result("D", "keep", "已手选播放版本，保留下载记录")
    if (valid and not ambiguous and len(hits) > 1 and row.get("download_status") != "error"
            and qb not in {"incomplete", "conflict"}):
        return result("D", "keep", "多个版本，沿用已确认的原条目")
    registered = (subscription_is_in_library(row) and row.get("library_status") == "in_library"
                  and row.get("download_status") in {"downloaded", "completed", "searching"})
    if can_update and unique and registered and qb in {"missing", "unbound"} and not old_downloads:
        if valid and qb == "missing" and row.get("qb_hash") and only["current"] and only["same_path"]:
            if not finding["stale"]:
                tier = "A" if row.get("download_message") == "已核对历史入库，未找到原 qB 哈希" else ""
                return result(tier, "keep", "播放已确认，未找到原 qB 哈希")
            if row.get("download_status") in {"downloaded", "completed"} and "等待" in (row.get("download_message") or ""):
                data["_patch"] = dict(download_message="已核对历史入库，未找到原 qB 哈希", download_status="completed")
                return result("A", "align", "仅校正等待状态，保留原 qB 哈希和播放关联")
        if (missing and not only["current"] and path and not chosen
                and trial.matches_title(av, {"title":row.get("jellyfin_item_name") or ""})):
            if only["same_path"]:
                return result("B", "rebind", "旧 ID 返回 404，原路径仅有一个 AV1 条目", only)
            if PurePosixPath(path).is_relative_to(DOWNLOADS):
                return result("C", "relocate", "旧 ID 返回 404，原下载目录与现有 AV1 路径不同", only)
    if not can_update:
        return result("E", "review", "旧条目或候选归属不明确，保留原记录")
    if not any(not o["blocked"] for o in options):
        return result("E", "review", "没有可核实的本地播放源，保留记录后重新核对")
    reason = ("旧 ID 指向不同路径，需逐片选择" if finding["jellyfin"] == "changed" else
              "存在过期洗版或处理异常，请先核实" if row.get("download_status") == "error" else
              "有多个播放版本，请手动选择" if len(hits) > 1 else finding["reason"])
    return result("E", "choose", reason)
