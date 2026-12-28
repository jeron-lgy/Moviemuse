"""Read-only playback gates and item-scoped Jellyfin notifications."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx


@dataclass(frozen=True)
class JellyfinPlayback:
    client: httpx.Client
    number: str
    path: str
    user_id: str

    def lookup(self, expected_id: str = "", *, linked: bool = False) -> dict | None:
        # Before creating a directory, continue to reject any competing match.
        params = {
            "Recursive": "true", "CollapseBoxSetItems": "false", "IncludeItemTypes": "Movie,Video,Episode",
            "UserId": self.user_id, "Fields": "Path,MediaSources,MediaStreams", "EnableUserData": "true",
        }
        query = {"Ids": expected_id} if expected_id else {"SearchTerm": self.number}
        data = self.client.get("/Items", params={**params, **query, "Limit": 40 if linked else 2}).raise_for_status().json()
        items = data["Items"]
        if data["TotalRecordCount"] != len(items):
            raise ValueError("Jellyfin 存在多个匹配条目")
        if expected_id and not items:
            # A vanished ID can mean reindexing or a different item at our path.
            # Never silently bind the latter even if the file size still matches.
            candidate = self.lookup(linked=True)
            if candidate and candidate["id"] != expected_id:
                raise ValueError("Jellyfin 条目身份或路径不一致")
            return candidate
        if linked and not expected_id:
            if not items:
                # A translated title may not contain the number. Limit the fallback
                # to newly added media and require the exact managed file.
                recent = self.client.get("/Items", params={**params, "SortBy": "DateCreated",
                    "SortOrder": "Descending", "Limit": 100}).raise_for_status().json()
                items = [i for i in recent["Items"] if i.get("Path") == self.path or
                         any(s.get("Path") == self.path for s in i.get("MediaSources") or [])]
            else:
                for other in items:
                    if other.get("Path") == self.path:
                        continue
                    if not other.get("Path") or any(s.get("Path") == self.path for s in other.get("MediaSources") or []):
                        raise ValueError("Jellyfin 存在多个匹配条目")
                items = [i for i in items if i["Path"] == self.path]
                if not items:
                    raise ValueError("Jellyfin 条目身份或路径不一致")
        if not items:
            return None
        if len(items) != 1:
            raise ValueError("Jellyfin 存在多个匹配条目")
        item = items[0]
        if (not item.get("Id") or (expected_id and item["Id"] != expected_id)
                or item.get("Path") != self.path):
            raise ValueError("Jellyfin 条目身份或路径不一致")
        sources = item.get("MediaSources") or []
        if not sources:
            return None
        if len(sources) != 1 or sources[0].get("Path") != self.path:
            raise ValueError("Jellyfin 播放源不唯一或路径不一致")
        source = sources[0]
        videos = [s for s in source.get("MediaStreams") or [] if s["Type"] == "Video" and not s.get("IsExternal")]
        if not videos or not source.get("Size"):
            return None
        user = item["UserData"]
        subtitles = [s.get("Path") for s in source.get("MediaStreams") or []
                     if s.get("Type") == "Subtitle" and s.get("IsExternal")]
        return dict(id=item["Id"], size=source["Size"], codec=videos[0]["Codec"].lower(),
                    title=item.get("Name", ""), subtitles=subtitles, has_subtitles=item.get("HasSubtitles") is True,
                    poster=bool((item.get("ImageTags") or {}).get("Primary")),
                    position=user["PlaybackPositionTicks"], favorite=user["IsFavorite"], played=user["Played"])

    def subtitle_proof(self, item, digest):
        """Confirm what the player sees, including stream index zero. No play session or user writes."""
        path = str(PurePosixPath(self.path).with_suffix(".zh-CN.srt"))
        if not item or not item.get("has_subtitles") or path not in item["subtitles"]:
            return None
        item_id = item["id"]
        if not re.fullmatch("[a-fA-F0-9-]{32,36}", item_id):
            raise ValueError("Jellyfin 条目标识异常")
        info = self.client.get(f"/Items/{item_id}/PlaybackInfo", params={"UserId": self.user_id})
        sources = info.raise_for_status().json().get("MediaSources") or []
        if len(sources) != 1:
            return None
        media = sources[0]
        streams = media.get("MediaStreams") or []
        video = [s for s in streams if s.get("Type") == "Video" and not s.get("IsExternal")]
        matches = [s for s in streams if s.get("Type") == "Subtitle" and s.get("IsExternal")
                   and s.get("Path") == path]
        if (media.get("Path") != self.path or media.get("Size") != item["size"] or not video
                or video[0].get("Codec", "").lower() != item["codec"] or len(matches) != 1):
            return None
        stream = matches[0]
        index, source_id = stream.get("Index"), media.get("Id", "")
        if (type(index) is not int or index < 0 or not re.fullmatch("[a-fA-F0-9-]{32,36}", source_id)
                or (stream.get("Language") or "").lower() not in ("zh-cn","zh","chi","zho","zh-hans")):
            return None
        url = f"/Videos/{item_id}/{source_id}/Subtitles/{index}/Stream.srt"
        sha, size = hashlib.sha256(), 0
        with self.client.stream("GET", url) as response:
            if response.status_code == 404:
                return None
            response.raise_for_status()
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 16 * 1024 * 1024:
                    raise ValueError("字幕响应过大")
                sha.update(chunk)
        if not size or sha.hexdigest() != digest:
            return None
        return dict(item=item_id, codec=item["codec"], size=item["size"], index=index, language=stream["Language"],
                    selected=media.get("DefaultSubtitleStreamIndex") == index, bytes=size, digest=digest)

    def idle(self, item_id: str) -> bool:
        sessions = self.client.get("/Sessions").raise_for_status().json()
        if not item_id or not isinstance(sessions, list):
            raise ValueError("无法核实 Jellyfin 播放会话")
        for session in sessions:
            if (session.get("PlayState") or {}).get("MediaSourceId") == item_id:
                return False
            playing = session.get("NowPlayingItem")
            if playing is None:
                continue
            if not playing.get("Id") or playing["Id"] == item_id or playing.get("Path") == self.path:
                return False
        return True

    def notify(self, item_id: str = "", *, images: bool = False) -> None:
        if item_id:
            self.client.post(f"/Items/{item_id}/Refresh", params={
                "metadataRefreshMode": "Default", "imageRefreshMode": "Default" if images else "None",
                "replaceAllMetadata": "false", "replaceAllImages": "false",
            }).raise_for_status()
        else:
            self.client.post("/Library/Media/Updated", json={
                "Updates": [{"Path": self.path, "UpdateType": "Created"}]
            }).raise_for_status()
