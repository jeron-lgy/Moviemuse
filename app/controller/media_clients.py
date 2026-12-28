"""Read catalog entries from Jellyfin. Detach only an exact single-file qB download."""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

import httpx

from .jellyfin.library import jellyfin_auth_headers
from .subscriptions import trial
from .torrents import torrent_info_hash

ITEM = re.compile(r"[a-fA-F0-9]{32}|[a-fA-F0-9-]{36}")


class Refused(ValueError):
    pass


def check(condition, message):
    if not condition:
        raise Refused(message)


class MediaClients:
    def __init__(self, settings):
        self.catalog_scope = ""
        self.catalog_paths = set()
        self.catalog_locations = set()
        self.shared_items = set()
        self.jf = settings.get("jellyfin") or {}
        self.qb = trial.downloader(settings.get("qbittorrent") or {})
        self.jelly = httpx.Client(base_url=self.jf.get("url") or "http://localhost",
                                  headers=jellyfin_auth_headers(self.jf), timeout=20, trust_env=False)
        self.downloads = httpx.Client(base_url=self.qb.get("url") or "http://localhost",
                                     headers={"Authorization": "Bearer " + (self.qb.get("api_key") or "")},
                                     timeout=15, trust_env=False)

    def close(self):
        self.downloads.close()
        self.jelly.close()

    def user(self):
        check(self.jf.get("url") and self.jf.get("api_key"), "请先配置 Jellyfin")
        matches = [u["Id"] for u in self.jelly.get("/Users").raise_for_status().json()
                   if u["Name"] == self.jf.get("username")]
        check(len(matches) == 1, "未找到唯一的 Jellyfin 用户")
        return matches[0]

    def catalog(self, roots):
        uid = self.user()
        folders = self.jelly.get("/Library/VirtualFolders").raise_for_status().json()
        self.catalog_paths.clear()
        self.catalog_locations.clear()
        self.shared_items.clear()
        self.catalog_scope = ""
        scope = [uid, self.jf.get("url"), self.qb.get("url")]
        items = set()
        seen = set()
        for folder in folders:
            locations = {Path(x) for x in folder.get("Locations") or []}
            if not any(loc.is_relative_to(root) or root.is_relative_to(loc) for root in roots for loc in locations):
                continue
            self.catalog_locations.update(locations)
            scope.append((folder["ItemId"], sorted(map(str, locations))))
            start = 0
            while True:
                data = self.jelly.get("/Items", params=dict(UserId=uid, ParentId=folder["ItemId"], Recursive="true",
                    Fields="Path,MediaSources,DateCreated", IncludeItemTypes="Movie,Video,Episode", Limit=250,
                    SortBy="SortName", SortOrder="Ascending", StartIndex=start, CollapseBoxSetItems="false")
                ).raise_for_status().json()
                for item in data["Items"]:
                    for source in item.get("MediaSources") or [item]:
                        path = source.get("Path") or item.get("Path") or ""
                        if source.get("IsRemote") or not path or (path, item["Id"]) in seen:
                            continue
                        seen.add((path, item["Id"]))
                        if item["Id"] in items:
                            self.shared_items.add(item["Id"])
                        items.add(item["Id"])
                        self.catalog_paths.add(path)
                        yield item, source, path
                start += len(data["Items"])
                if start >= data["TotalRecordCount"]:
                    break
                check(data["Items"], "媒体库返回不完整，请重新同步")
        if self.catalog_locations:
            self.catalog_scope = hashlib.sha256(repr(scope).encode()).hexdigest()

    def confirm_playback(self, item_id, target):
        check(ITEM.fullmatch(item_id), "播放条目编号已变化")
        params = dict(Ids=item_id, Fields="Path,MediaSources", UserId=self.user())
        rows = self.jelly.get("/Items", params=params).raise_for_status().json()["Items"]
        check(len(rows) == 1 and rows[0]["Id"] == item_id, "播放条目已变化，请重新同步")
        sources = rows[0].get("MediaSources") or rows
        check(len(sources) == 1 and not sources[0].get("IsRemote")
              and (sources[0].get("Path") or rows[0].get("Path")) == str(target),
              "播放条目已共用或位置已变化，请重新同步")

    def covers(self, path):
        return any(path.is_relative_to(root) and root.is_dir() for root in self.catalog_locations)

    def poster(self, key):
        check(ITEM.fullmatch(key), "无效的媒体条目")
        response = self.jelly.get(f"/Items/{key}/Images/Primary", params={"maxWidth": 360, "quality": 85})
        mime = response.headers.get("content-type", "").split(";")[0]
        if response.status_code == 200 and mime in ("image/jpeg", "image/png", "image/webp"):
            return response.content, mime
        return None

    def missing(self, uid, item):
        return (ITEM.fullmatch(item) and self.jelly.get(f"/Users/{uid}/Items/{item}").status_code == 404)

    def playing(self):
        sessions = self.jelly.get("/Sessions").raise_for_status().json()
        return {s["NowPlayingItem"].get("Id") for s in sessions if s.get("NowPlayingItem")}

    def refresh(self):
        self.jelly.post("/Library/Refresh").raise_for_status()

    def torrents(self):
        check(self.qb.get("api_key") and self.qb.get("url"), "qB 未配置，暂时不能确认做种关系")
        rows = self.downloads.get("/api/v2/torrents/info").raise_for_status().json()
        check(isinstance(rows, list), "无法读取 qB 清单")
        return {r["hash"].lower(): r for r in rows}

    def verify(self, digest, path, torrents):
        t = torrents.get(digest)
        check(t and re.fullmatch("[a-f0-9]{40}", digest), "未找到原 qB 任务，保留原文件")
        check(t["content_path"] == str(path) and t.get("progress") == 1 and t.get("amount_left") == 0,
              "下载未完成或路径已变")
        check(t.get("state") in {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP", "forcedUP"},
              "qB 状态不可清理")
        files = self.downloads.get("/api/v2/torrents/files", params={"hash":digest}).raise_for_status().json()
        check(len(files) == 1 and files[0]["size"] == path.stat().st_size
              and Path(t["save_path"]) / files[0]["name"] == path and ".." not in Path(files[0]["name"]).parts
              and not Path(files[0]["name"]).is_absolute(), "多文件种子或文件归属不明确，保留下载")
        return {k:t.get(k) or "" for k in ("save_path","category","tags","content_path","hash")} | {
            "stopped": t["state"] in {"stoppedUP","pausedUP"}, "downloader": self.downloader_id()}

    def export(self, digest):
        raw = self.downloads.get("/api/v2/torrents/export", params={"hash":digest}).raise_for_status().content
        check(torrent_info_hash(raw).lower() == digest, "无法备份并校验种子，已取消操作")
        return raw

    def _wait(self, digest, predicate):
        for _ in range(25):
            rows = self.downloads.get("/api/v2/torrents/info", params={"hashes":digest}).raise_for_status().json()
            if predicate(rows):
                return
            time.sleep(.2)
        raise Refused("qB 回执未确认，请在回收站复核")

    def detach(self, seed):
        digest = seed["hash"]
        self.downloads.post("/api/v2/torrents/stop", data={"hashes":digest}).raise_for_status()
        self._wait(digest, lambda rows: len(rows) == 1 and rows[0]["hash"] == digest
                   and rows[0].get("state") in {"stoppedUP", "pausedUP"}
                   and rows[0].get("content_path") == seed["content_path"])
        self.downloads.post("/api/v2/torrents/delete",
                            data={"hashes":digest, "deleteFiles":"false"}).raise_for_status()
        self._wait(digest, lambda rows: rows == [])

    def downloader_id(self):
        check(self.qb.get("url") and self.qb.get("api_key"), "请先连接原 qB 下载器")
        return hashlib.sha256(self.qb["url"].rstrip("/").encode()).hexdigest()

    def check_seed(self, seed, raw=None):
        digest = seed["hash"]
        check(re.fullmatch("[a-f0-9]{40}", digest), "种子标识无效")
        downloader = self.downloader_id()
        check(seed.get("downloader", downloader) == downloader, "qB 下载器已变化，请核对原连接")
        if raw is not None:
            check(torrent_info_hash(raw).lower() == digest, "种子备份不匹配")

    def restored_torrent(self, seed):
        self.check_seed(seed)
        digest = seed["hash"]
        rows = self.downloads.get("/api/v2/torrents/info", params={"hashes": digest}).raise_for_status().json()
        check(isinstance(rows, list) and len(rows) <= 1, "无法确认唯一的 qB 任务")
        if not rows:
            return None
        item = rows[0]
        check(item.get("hash") == digest and item.get("content_path") == seed["content_path"]
              and Path(item["save_path"]) == Path(seed["save_path"]), "qB 任务或保存位置已变化")
        return item

    def restored_files(self, seed, size):
        files = self.downloads.get("/api/v2/torrents/files", params={"hash": seed["hash"]}).raise_for_status().json()
        check(len(files) == 1 and files[0]["size"] == size and files[0].get("priority", 1) > 0,
              "种子文件数量、大小或下载选择已变化")
        name = Path(files[0]["name"])
        check(not name.is_absolute() and ".." not in name.parts
              and Path(seed["save_path"]) / name == Path(seed["content_path"]), "种子文件位置不匹配")
        return files[0]

    def restored_pieces(self, seed):
        response = self.downloads.get("/api/v2/torrents/properties", params={"hash": seed["hash"]})
        if response.status_code in {405, 501}:
            return {}
        return response.raise_for_status().json()

    def restore(self, seed, raw):
        self.check_seed(seed, raw)
        check(self.restored_torrent(seed) is None, "原种已被重新添加")
        # qB renamed paused to stopped. Both forms explicitly disable transfer.
        response = self.downloads.post("/api/v2/torrents/add", files={"torrents": ("restore.torrent", raw)},
            data={"savepath": seed["save_path"], "category": seed["category"], "tags": seed["tags"],
                  "stopped": "true", "paused": "true", "autoTMM": "false",
                  "skip_checking": "false", "seedMode": "false"}).raise_for_status()
        check(not response.text.strip().lower().startswith("fail"), "qB 未接受种子，请核对备份和下载目录")

    def recheck(self, seed):
        self.check_seed(seed)
        self.downloads.post("/api/v2/torrents/recheck", data={"hashes": seed["hash"]}).raise_for_status()
