"""Opt-in single synthetic download. Only the controller sees credentials.

The file peer runs offline with a narrow media mount. Its stdin/stdout carry
only intents and file receipts. No web route, directory scan or qB adoption.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path


LOCAL_ANNOUNCE = b"d8:announce27:http://127.0.0.1:1/announce4:info"
SEED_STATES = {"stalledUP", "uploading", "queuedUP", "forcedUP"}
CATEGORY = "moviemuse-new"
SCRAPER_UID = 48199


def require(condition, message):
    if not condition:
        raise ValueError(message)


def send(data):
    print(json.dumps(data), flush=True, file=sys.__stdout__)


def receive():
    return json.loads(input())


def request(action, **kwargs):
    send(dict(action=action, **kwargs))
    return receive()


def private_torrent(path):
    def encode(value):
        return str(len(value)).encode() + b":" + value

    pieces = bytearray()
    with path.open("rb") as stream:
        while chunk := stream.read(262144):
            pieces.extend(hashlib.sha1(chunk).digest())
    info = (b"d6:lengthi%de4:name" % path.stat().st_size + encode(path.name.encode()) +
            b"12:piece lengthi262144e6:pieces" + encode(bytes(pieces)) + b"7:privatei1ee")
    return LOCAL_ANNOUNCE + info + b"e"


def paths(number, root):
    require(re.fullmatch(r"MMPLAY-[0-9]{8}", number), "仅允许独立开发样片")
    name = number + ".mp4"
    return (root / "downloads" / number / name, root / "library" / number / name,
            Path("/sandbox/input") / number / name, Path("/sandbox/output") / number / name)


def scrape(slot, record, timeout=180):
    from app.controller.postprocessing.instant_play import metadata_receipt

    video = slot.target
    required = {video.name, video.stem + ".nfo", "poster.jpg", "thumb.jpg", "fanart.jpg"}
    until = time.monotonic() + timeout
    with slot.allow_sidecars(record, SCRAPER_UID):
        while time.monotonic() < until:
            if {p.name for p in video.parent.iterdir()} == required:
                time.sleep(1)
                break
            time.sleep(2)
        else:
            raise ValueError("MDC-NG 未按时生成四份原地元数据")
    require({p.name for p in video.parent.iterdir()} == required, "原地整理产生了额外文件")
    return metadata_receipt(video, SCRAPER_UID)


def files(source, target, staged, product, acceptance=False):
    from app.controller.postprocessing.instant_play import PlaybackLink, copy_verified, file_identity, output_digest

    slot = PlaybackLink(source, target)

    def idle():
        return request("idle") is True

    def prepare():
        send("start-catalog")
        require(receive() == "catalog-ready", "未确认单片刮削环境")

    while True:
        command = receive()
        action = command["action"]
        if action == "exit":
            return
        if action == "check":
            send(all(p.is_dir() and p == p.resolve() for p in
                     (source.parent.parent, source.parents[2] / "library", staged.parent.parent, product.parent.parent)))
            continue
        if action == "sample":
            require(source.parent.parent.resolve(strict=True) == source.parent.parent, "下载目录不明确")
            source.parent.mkdir()
            audio = ["-an"]
            if acceptance:
                audio = ["-stream_loop", "-1", "-i", "/speech.wav", "-c:a", "aac", "-b:a", "96k"]
            mask = os.umask(0o027)
            try:
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi", "-i",
                                "testsrc2=size=480x270:rate=12", *audio, "-t", "360", "-c:v", "libx264",
                                "-crf", "27", "-threads", "3", "-preset", "veryfast", "-metadata",
                                "title=" + source.stem, "-movflags", "+faststart", str(source)], check=True)
            finally:
                os.umask(mask)
            send(dict(sha256=output_digest(source), torrent=base64.b64encode(private_torrent(source)).decode(),
                      size=source.stat().st_size))
        elif action == "expose":
            if target.parent.parent == Path("/media/test"):
                # Separate bind mounts give EXDEV. Only the host can perform this
                # link, to the fresh empty directory reserved by this invocation.
                record = dict(source=str(source), path=str(target), sha256=command["sha256"],
                              identity=file_identity(source), folder=target.parent.stat().st_ino)
                require(record["sha256"] == output_digest(source) and source.stat().st_nlink == 1
                        and not any(target.parent.iterdir()), "测试目录或下载源有变化")
                send("link-test")
                require(receive() == "linked", "未确认新硬链接")
                slot.check_original(record)
                send(record)
            else:
                send(slot.expose(command["sha256"], prepare=prepare if acceptance else None))
        elif action == "metadata" and acceptance:
            metadata = scrape(slot, command["record"])
            send("stop-catalog")
            send(metadata)
        elif action == "stage":
            record = command["record"]
            slot.check_original(record)
            staged.parent.mkdir()
            send(copy_verified(source, staged, record["sha256"]))
        elif action == "switch":
            mask = os.umask(0o027)
            try:
                send(slot.switch(command["record"], product, command["digest"], idle,
                                 subtitle_digest=command.get("subtitle", "")))
            finally:
                os.umask(mask)
        elif action == "settle":
            send(slot.settle(command["record"], command["change"], rollback=command["rollback"]))
        else:
            raise ValueError("未知文件操作")


def verify_seed(row, number, digest, source, size, category=""):
    require(row["hash"] == digest and row["tags"] == number and row["name"] == source.name
            and row["private"] is True and row["auto_tmm"] is False
            and row.get("category", "") == category
            and row["content_path"] == str(source) and row["save_path"].rstrip("/") == str(source.parent)
            and row["progress"] == 1 and row["amount_left"] == 0 and row["size"] == row["completed"] == size
            and row["state"] in SEED_STATES,
            "种子归属、路径或完整性发生变化")


def check_category(qb, source, category):
    if category:
        categories = qb.get("torrents/categories").raise_for_status().json()
        category_info = categories.get(category) or {}
        require(category == CATEGORY and category_info.get("savePath", "").rstrip("/") == str(source.parent.parent)
                and not category_info.get("download_path"), "qB 新分类或保存路径不匹配")


def verify_pieces(qb, digest, staged):
    def get(name):
        return qb.get("torrents/" + name, params={"hash": digest}).raise_for_status().json()

    with staged.open("rb") as stream:
        expected = [hashlib.sha1(piece).hexdigest() for piece in iter(lambda: stream.read(262144), b"")]
    require(expected and get("pieceHashes") == expected and get("pieceStates") == [2] * len(expected),
            "qB 完整分片与已核验样片不匹配")
    trackers = get("trackers")
    active = [row["url"] for row in trackers if not row["url"].startswith("**")]
    require(active == ["http://127.0.0.1:1/announce"]
            and all(row["status"] == 0 for row in trackers if row["url"].startswith("**")),
            "私有样片发现了非预期的 tracker 或公共发现渠道")
    return len(expected)


def add_sample(qb, number, source, sample, category=""):
    from app.controller.torrents import torrent_info_hash

    blob = base64.b64decode(sample["torrent"], validate=True)
    digest = torrent_info_hash(blob)
    prefs = qb.get("app/preferences").raise_for_status().json()
    require(digest and blob.startswith(LOCAL_ANNOUNCE + b"d")
            and blob.endswith(b"7:privatei1eee") and not any(prefs[k] for k in (
        "add_trackers_enabled", "add_trackers_from_url_enabled", "autorun_enabled",
        "autorun_on_torrent_added_enabled", "temp_path_enabled")), "qB 不满足隔离条件")
    require(qb.get("torrents/info", params={"hashes": digest}).raise_for_status().json() == [],
            "已存在相同哈希，禁止接管")
    check_category(qb, source, category)
    # One POST only. A timeout never triggers another add or changes existing labels.
    qb.post("torrents/add", data={"savepath": str(source.parent), "category": category,
                                 "autoTMM": "false", "tags": number,
                                 "skip_checking": "false", "stopped": "false", "contentLayout": "Original"},
            files={"torrents": (number + ".torrent", blob, "application/x-bittorrent")}).raise_for_status()
    return digest


def accepted_digest(post, task_id, number, worker, record, product):
    from app.controller.postprocessing.identity import verify_output

    task = post.get_task(task_id)
    version = post.active_version(number)
    data = task["data"]
    require(task["status"] == "completed" and not task["error_code"] and task["av_id"] == number
            and task["task_type"] == ("subscription" if record.get("run") else "external_qb")
            and task["torrent_hash"] == record["hash"]
            and data["instant_play"] == record and data["worker_id"] == worker
            and data["source_trash"]["status"] == "skipped" and version and version["codec"] == "av1"
            and version["metadata"]["task_id"] == task_id and version["id"] == data["version_id"]
            and version["path"] == task["output_path"] == str(product)
            and verify_output(task, str(product)), "未获得本次 Worker 的已验收 AV1 成品")
    return data["worker_done"]["output_sha256"], version["file_size"]


def publish(post, task_id, gate, record, digest, size, verify, *, timeout=180, subtitle=""):
    """One guarded switch. A failed verification never edits user data."""
    before = gate.lookup(record["item"])
    original_codec = record.get("original_codec", "h264")
    require(before and before["codec"] == original_codec and before["size"] == record["identity"]["size"],
            "原播放条目未就绪")

    def note(stage, message, **data):
        post.add_event(task_id, "info", stage, message, data)

    def settle(rollback):
        for attempt in range(61):
            verify()
            if rollback:
                require(gate.idle(before["id"]), "播放中，保留回退链接供核对")
            result = request("settle", record=record, change=change, rollback=rollback)
            if result is True:
                return
            require(result is False, "播放目录回执异常")
            if not attempt:
                note("playback_handle_pending", "等待 Unraid 释放原片句柄，保留回退链接")
            time.sleep(2)
        raise RuntimeError("原片句柄未释放，已保留回退链接供核对")

    send(dict(action="switch", record=record, digest=digest, subtitle=subtitle))
    while True:
        response = receive()
        if response is None:
            note("playback_deferred", "正在播放，延后切换")
            return False
        if response.get("action") != "idle":
            change = response
            break
        verify()
        current = gate.lookup(before["id"])
        require(current and current["codec"] == original_codec and current["size"] == before["size"],
                "播放源发生变化")
        before = current
        send(gate.idle(before["id"]))

    note("playback_switched", "已切换 AV1，等待单条媒体探测", change=change, before=before)
    gate.notify(before["id"])
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        after = gate.lookup(before["id"])
        if (after and after["codec"] == "av1" and after["size"] == size
                and (not subtitle or str(Path(record["path"]).with_suffix(".zh-CN.srt")) in after["subtitles"])):
            settle(False)
            preserved = all(before[k] == after[k] for k in ("position", "favorite", "played"))
            note("playback_confirmed", "Jellyfin 已确认同路径 AV1", after=after, preserved=preserved)
            return True
        time.sleep(3)
    settle(True)
    note("playback_rollback", "单条探测超时，已恢复原片")
    gate.notify(before["id"])
    raise RuntimeError("Jellyfin 未确认 AV1，原片已恢复")


def dispatch_one(services, peer, dispatch, worker, task_id, record, staged, product, verify):
    from app.shared.transcode_output import output_digest
    from devtools.unraid_link import WORKER

    post = services.postprocess()
    while True:
        task = post.get_task(task_id)
        require(task and task["status"] == "waiting_worker" and task["data"]["instant_play"] == record
                and task["torrent_hash"] == record["hash"] and task["input_path"] == str(staged)
                and not task["data"].get("worker_job_id") and not task["error_code"],
                "等待期间任务已变化")
        require(peer.backend_url() == WORKER, "开发 Worker 地址不符")
        status = peer.status()
        if status.get("online") and status.get("compute_enabled") is not False:
            require(status.get("worker_id") == worker, "开发 Worker 身份变化")
            verify()
            require(not os.path.lexists(product.parent) and output_digest(staged) == record["sha256"],
                    "输入有变化或输出已存在")
            result = dispatch(task_id)
            if result["status"] == "sent_to_worker":
                break
            require(result["status"] == "waiting_worker", "单项派发未确认，请核对")
        time.sleep(30)
    while True:
        task = post.get_task(task_id)
        if task["status"] == "completed":
            return
        require(task["status"] in {"sent_to_worker", "transcoding", "worker_done", "transcode_validating",
                                   "transcode_done", "subtitle_processing", "subtitle_validating",
                                   "version_validating", "jellyfin_refreshing"}, "转码未通过，保留原片")
        time.sleep(5)


def approved_subtitle(post, number, product):
    """Require the accepted task's paired SRT/VTT; offer one Chinese track in Jellyfin."""
    from app.shared.subtitle_service import parse_subtitle_timestamp
    from app.shared.transcode_output import output_digest

    version = post.active_version(number)
    validation = version["metadata"]["subtitle_validation"]
    srt = product.with_suffix(".zh-CN.srt")
    require(version["has_chinese_subtitle"] and validation["ok"] and validation["path"] == str(srt),
            "字幕未验收或文件不属于当前版本")

    def cues(path):
        require(path.resolve(strict=True) == path and path.stat().st_nlink == 1
                and path.stat().st_size < 16 * 1024 * 1024, "字幕文件异常")
        raw = path.read_text(encoding="utf-8-sig")
        timeline = [tuple(map(parse_subtitle_timestamp, line.split(" --> ")))
                    for line in raw.splitlines() if " --> " in line]
        require(re.search(r"[\u4e00-\u9fff]", raw) and len(timeline) == validation["cue_count"] > 0
                and all(0 <= start < end <= validation["video_duration"] + .25 for start, end in timeline),
                "字幕内容或时间轴异常")
        return timeline

    digest = output_digest(srt)
    require(cues(srt) == cues(srt.with_suffix(".vtt")) and output_digest(srt) == digest,
            "SRT 与 VTT 时间轴不一致或文件有变化")
    return digest


def direct_stream(gate, record, expected):
    item = gate.lookup(record["item"])
    digest = hashlib.sha256()
    with gate.client.stream("GET", f"/Videos/{record['item']}/stream",
                            params={"static": "true", "mediaSourceId": record["item"]}) as stream:
        stream.raise_for_status()
        for data in stream.iter_bytes():
            digest.update(data)
    require(digest.hexdigest() == expected, "Jellyfin 直接播放内容摘要不匹配")
    return dict(item=item, sha256=digest.hexdigest())


def delivered_assets(gate, record, subtitle):
    """Validate bytes fetched from the new item without touching any user data."""
    identifier = record["item"]
    metadata = record["metadata"]
    require(gate.lookup(identifier)["title"] == metadata["title"], "Jellyfin 未读取本片 NFO")
    data = gate.client.get("/Items/" + identifier, params={"UserId": gate.user_id}).raise_for_status().json()
    source, = data["MediaSources"]
    require(data["Id"] == identifier and source["Path"] == record["path"] and source["Id"] == identifier,
            "播放源已更换")
    track, = [stream for stream in source["MediaStreams"]
              if stream["Type"] == "Subtitle" and stream.get("IsExternal")]
    require(track["Path"] == str(Path(record["path"]).with_suffix(".zh-CN.srt"))
            and track["Language"].lower() == "zh-cn" and track["Codec"] == "subrip", "简中字幕轨道异常")
    response = gate.client.get(f"/Videos/{identifier}/{identifier}/Subtitles/{track['Index']}/Stream.srt")
    require(hashlib.sha256(response.raise_for_status().content).hexdigest() == subtitle, "Jellyfin 字幕不一致")
    for kind, name in (("Primary", "poster.jpg"), ("Thumb", "thumb.jpg"), ("Backdrop", "fanart.jpg")):
        image = gate.client.get(f"/Items/{identifier}/Images/{kind}").raise_for_status()
        require(hashlib.sha256(image.content).hexdigest() == metadata["files"][name]["sha256"],
                "Jellyfin 图片与刮削结果不一致")


def set_new_progress(gate, record):
    """Once, after item identity and ownership checks. No restore after the switch."""
    from datetime import datetime, timezone

    item = gate.lookup(record["item"])
    require(item and gate.idle(item["id"]) and not any(item[k] for k in ("played", "favorite", "position"))
            and item["codec"] == "h264" and item["title"] == record["metadata"]["title"]
            and item["poster"] and item["size"] == record["identity"]["size"], "新样片或用户初始状态不符")
    api = f"/UserItems/{item['id']}/UserData"
    params = {"userId": gate.user_id}
    data = gate.client.get(api, params=params).raise_for_status().json()
    require(not any(data[k] for k in ("Played", "IsFavorite", "PlaybackPositionTicks", "PlayCount")),
            "已有观看记录，拒绝写入")
    data.update(PlaybackPositionTicks=1230000000, PlayedPercentage=123/3.6, Played=False, IsFavorite=True,
                PlayCount=1, LastPlayedDate=datetime.now(timezone.utc).isoformat())
    gate.client.post(api, params=params, json=data).raise_for_status()
    fresh = gate.lookup(item["id"])
    require(fresh["position"] == 1230000000 and fresh["favorite"] and not fresh["played"],
            "样片续播或收藏未确认")
    return fresh


@contextmanager
def playback_probe(gate, record, key, task_id):
    """One new playback device, scoped to the owned synthetic item."""
    client = gate.client
    device = gate.number
    item = gate.lookup(record["item"])
    require(item and item["codec"] == "h264" and gate.idle(item["id"])
            and not any(x.get("DeviceId") == device for x in client.get("/Sessions").raise_for_status().json()),
            "已有播放会话或同名测试设备")
    headers = {"Authorization": ('MediaBrowser Client="MovieMuse Dev", Device="Private Probe", '
                                 f'DeviceId="{device}", Version="1.0", Token="{key}"')}
    body = dict(ItemId=item["id"], MediaSourceId=item["id"], PositionTicks=item["position"], CanSeek=True,
                PlayMethod="DirectPlay", PlaySessionId=task_id)
    client.post("/Sessions/Capabilities", headers=headers, json={"SupportsMediaControl": False}).raise_for_status()
    try:
        client.post("/Sessions/Playing", headers=headers, json=body).raise_for_status()
        require(any(row.get("DeviceId") == device and (row.get("NowPlayingItem") or {}).get("Id") == item["id"]
                    for row in client.get("/Sessions").raise_for_status().json()), "样片播放会话未确认")
        yield
    finally:
        client.post("/Sessions/Playing/Stopped", headers=headers, json=body).raise_for_status()


def standard_library(folders, target):
    library, = [f for f in folders if str(target.parent.parent) in f["Locations"]]
    options = library["LibraryOptions"]
    require(library["Name"] == "MovieMuse" and library["CollectionType"] == "movies"
            and library["Locations"] == [str(target.parent.parent)] and library["ItemId"]
            and options["EnableRealtimeMonitor"] and not options["EnableInternetProviders"]
            and not options.get("SaveLocalMetadata") and not options.get("MetadataSavers")
            and options.get("LocalMetadataReaderOrder") == ["Nfo"], "标准媒体库配置异常")
    return library["ItemId"]


def require_library_root(client, library_id, path):
    # An empty directory can be skipped during initial library registration.
    # A virtual folder alone is insufficient. Never repair this by scanning
    # every collection, or removing an existing library during a trial.
    result = client.get("/Items", params={
        "ParentId": library_id, "Fields": "Path", "Recursive": "true",
        "IncludeItemTypes": "Folder", "Limit": 100,
    }).raise_for_status().json()
    require(any(i.get("Path") == str(path) and i.get("Type") == "Folder" for i in result["Items"]),
            "Jellyfin 未登记标准库物理目录，请在目录非空时完成新库初始化")


def discover_original(gate, sample, record):
    # The path was already announced. Only refresh the new item if it was
    # indexed before MDC finished writing the local metadata.
    metadata = record.get("metadata")
    refresh_at = 0
    for retry in range(90):
        item = gate.lookup()
        if item and (item["codec"], item["size"]) == (record.get("original_codec", "h264"), sample["size"]):
            if not metadata or (item["title"] == metadata["title"] and item["poster"]):
                return item
            if retry >= refresh_at:
                refresh_at = retry + 15
                gate.client.post("/Items/" + item["id"] + "/Refresh", params={
                    "metadataRefreshMode": "FullRefresh", "imageRefreshMode": "Default",
                    "replaceAllMetadata": "false", "replaceAllImages": "false",
                }).raise_for_status()
        time.sleep(3)
    raise RuntimeError("Jellyfin 未确认原片或元数据，停止派发")


def control(source, target, staged, product, check_only, acceptance=False):
    import httpx
    from app.controller.jellyfin.library import jellyfin_auth_headers
    from app.controller.jellyfin.playback import JellyfinPlayback
    from app.controller.subscriptions import trial
    from app.main import controller_services as services, api_run_postprocess_task, task_recovery
    from devtools.activity import jobs_busy

    require(os.getenv("MOVIEMUSE_INSTANCE_ID") == "unraid-dev" and os.getenv("APP_DATA_DIR") == "/data"
            and Path("/data/.subscription-preview").is_file(), "仅供独立开发副本使用")
    state = trial.read()
    require(state.get("phase") == "done", "旧单片实测尚未结束")
    config = trial.check_settings(services, state)
    post = services.postprocess()
    jf = config["jellyfin"]
    number = source.stem

    def isolated():
        trial.check_settings(services, state)
        settings = post.get_settings()
        require(not settings["external_qb_trash_source_enabled"]
                and settings["target_encoder"] == "av1_nvenc" and settings["ffmpeg_mode"] == "standard",
                "转码或源文件保留设置发生变化")

    isolated()
    require(not jobs_busy(Path("/data")) and not post.tasks_for_av(number) and not post.active_version(number)
            and not services.subscriptions().is_av_subscribed(number)
            and not any(os.path.lexists(p.parent) for p in (staged, product)), "有在途任务或编号已占用")

    with httpx.Client(base_url=jf["url"], headers=jellyfin_auth_headers(jf), trust_env=False, timeout=20) as client, \
            httpx.Client(base_url=trial.QB + "/api/v2/", trust_env=False, timeout=20,
                         headers={"Authorization": "Bearer " + config["qbittorrent"]["api_key"]}) as qb:
        user, = [u["Id"] for u in client.get("/Users").raise_for_status().json() if u["Name"] == jf["username"]]
        gate = JellyfinPlayback(client, number, str(target), user)
        folders = client.get("/Library/VirtualFolders").raise_for_status().json()
        libraries = [Path(path) for lib in folders for path in lib["Locations"]]
        hidden = [source.parents[2] / child for child in ("downloads", "processing", "trash")]
        require(libraries.count(target.parent.parent) == 1 and sum(target.is_relative_to(p) for p in libraries) == 1
                and not any(d.is_relative_to(p) or p.is_relative_to(d) for d in hidden for p in libraries),
                "Jellyfin 目录未隔离")
        require(not gate.lookup() and request("check"), "已有条目或挂载异常")
        qb.get("app/version").raise_for_status()
        standard = target.parent.parent == source.parents[2] / "library"
        category = CATEGORY if standard else ""
        library_id = standard_library(folders, target) if standard else ""
        if library_id:
            require_library_root(client, library_id, target.parent.parent)
        check_category(qb, source, category)
        require(not acceptance or (standard and source.parents[2] == Path("/media/moviemuse")),
                "完整验收仅限独立标准库")
        if check_only:
            return

        sample = request("sample")
        digest = add_sample(qb, number, source, sample, category)

        def rows():
            return qb.get("torrents/info", params={"hashes": digest}).raise_for_status().json()

        def verify():
            isolated()
            row, = rows()
            verify_seed(row, number, digest, source, sample["size"], category)

        for _ in range(60):
            items = rows()
            if len(items) == 1 and items[0]["state"] in SEED_STATES:
                break
            time.sleep(2)
        verify()
        record = request("expose", sha256=sample["sha256"])
        if record == "catalog-ready" and acceptance:
            send("catalog-ready")
            record = receive()
        if record == "linked":
            send("linked")
            record = receive()
        gate.notify()
        if acceptance:
            record["metadata"] = request("metadata", record=record)
            verify()
        item = discover_original(gate, sample, record)
        record.update(hash=digest, item=item["id"])
        verify()
        request("stage", record=record)
        require(not post.tasks_for_av(number), "已存在同编号任务")
        task_id = post.create_task(av_id=number, task_type="external_qb", status="created", target_codec="av1",
                                   data={"instant_play": record})["id"]
        require(post.update_task(task_id, expected_status="created", input_path=str(staged),
                                 torrent_hash=digest, needs_subtitle=acceptance, status="waiting_worker"), "创建单项任务失败")
        post.add_event(task_id, "info", "playback_original", "原片已可播放，等待开发 Worker", record)
        try:
            if acceptance:
                verify()
                count = verify_pieces(qb, digest, staged)
                post.add_event(task_id, "info", "playback_pieces", "私有种子全部分片核验通过", {"count": count})
                set_new_progress(gate, record)
                post.add_event(task_id, "info", "playback_wait_test", "模拟此单项暂不派发，核验原片直读",
                               direct_stream(gate, record, record["sha256"]))
                time.sleep(30)
            dispatch_one(services, task_recovery.compute, api_run_postprocess_task, state["worker"],
                         task_id, record, staged, product, verify)
            if acceptance:
                proof = accepted_digest(post, task_id, number, state["worker"], record, product)
                subtitle = approved_subtitle(post, number, product)
                with playback_probe(gate, record, jf["api_key"], task_id):
                    require(not publish(post, task_id, gate, record, *proof, verify, subtitle=subtitle),
                            "播放中未延后切换")
                    post.add_event(task_id, "info", "playback_busy_test", "播放中仍可直读原片",
                                   direct_stream(gate, record, record["sha256"]))
            while True:
                proof = accepted_digest(post, task_id, number, state["worker"], record, product)
                subtitle = approved_subtitle(post, number, product) if acceptance else ""
                if publish(post, task_id, gate, record, *proof, verify, subtitle=subtitle):
                    if acceptance:
                        final = direct_stream(gate, record, proof[0])
                        verify()
                        delivered_assets(gate, record, subtitle)
                        final["pieces"] = verify_pieces(qb, digest, staged)
                        require(final["item"]["position"] == 1230000000 and final["item"]["favorite"]
                                and not final["item"]["played"], "切换后用户数据有变化，未进行补偿")
                        post.add_event(task_id, "info", "playback_stream_test", "直读验收完成", final)
                    break
                time.sleep(15)
                while not gate.idle(item["id"]):
                    time.sleep(15)
        except Exception as exc:
            post.add_event(task_id, "warning", "playback_review", "播放文件待核对：" + type(exc).__name__)
            raise


def remote(role, number, root, library, mode, profile="video"):
    sys.stdout = sys.stderr
    os.umask(0o007)
    source, target, staged, product = paths(number, Path(root))
    if library == "test":
        target = Path("/media/test") / number / source.name
    if role == "files":
        files(source, target, staged, product, profile == "acceptance")
    else:
        control(source, target, staged, product, mode == "check", profile == "acceptance")
        send(dict(action="exit"))


def upload_speech(number, data):
    """One exclusive, private test voice input. No network share write access needed."""
    require(re.fullmatch(r"MMPLAY-[0-9]{8}", number) and len(data) <= 32 * 1024 * 1024
            and data[:4] == b"RIFF" and data[8:12] == b"WAVE", "需要一份独立的 WAV 测试语音")
    command = f"""set -euo pipefail
dev=/mnt/user/appdata/moviemuse-dev
[[ -f "$dev/.moviemuse-dev-v1" && "$(realpath -e "$dev/private")" = "$dev/private" ]]
cd "$dev/private"
[[ "$(stat -c %u:%a .)" = 0:700 && ! -e {number}.wav && ! -L {number}.wav ]]
umask 077
set -C
cat > {number}.wav
[[ "$(sha256sum {number}.wav | cut -d ' ' -f1)" = {hashlib.sha256(data).hexdigest()} ]]
chown 99:100 {number}.wav"""
    subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "unraid", "bash -c " + shlex.quote(command)],
                   input=data, check=True)


def main():
    import argparse
    from devtools import unraid

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", action="store_true", help="新增一条独立私有样片，默认仅检查")
    parser.add_argument("--library", choices=["test", "standard"], default="standard")
    parser.add_argument("--acceptance", type=Path, metavar="WAV",
                        help="只对新标准样片启用 MDC、字幕和模拟观看测试，需本地测试语音")
    parser.add_argument("--root", default="/media/moviemuse")
    args = parser.parse_args()
    require(re.fullmatch(r"/media/moviemuse(?:-[a-z0-9]+)?", args.root), "仅允许开发专用根目录")
    require(not args.acceptance or (args.library == "standard" and args.root == "/media/moviemuse"),
            "带语音验收只支持标准开发目录")
    number = f"MMPLAY-{secrets.randbelow(90000000) + 10000000}"
    manifest = json.loads(unraid.remote("read"))
    for name in ("app/controller/postprocessing/instant_play.py", "app/controller/jellyfin/playback.py"):
        require(manifest.get(name) == unraid.digest((unraid.ROOT / name).read_bytes()), "请先同步未发布的服务")
    version = unraid.digest(unraid.encode(manifest))
    script = Path(__file__).with_suffix(".sh").read_text(encoding="utf-8")
    if args.acceptance:
        script = Path(__file__).with_name("instant_mdc.sh").read_text(encoding="utf-8") + "\n" + script
    code = Path(__file__).read_text(encoding="utf-8")
    profile = "acceptance" if args.acceptance else "video"
    catalog = Path(__file__).with_name("mdc_catalog.py").read_text(encoding="utf-8") if args.acceptance else ""
    for mode in (["check", "start"] if args.start else ["check"]):
        params = [number, args.root, args.library, mode, version, profile]
        if mode == "start" and args.acceptance:
            upload_speech(number, args.acceptance.read_bytes())
        payload = ("set -- " + shlex.join(params) + "\nprog=" + shlex.quote(code)
                   + "\ncatalog=" + shlex.quote(catalog) + "\n" + script)
        subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "unraid", "bash -s"],
                       input=payload.encode(), check=True)
        print("开发连接及目录检查通过" if mode == "check" else "已启动独立样片 " + number)


if __name__ == "__main__":
    if sys.argv[1:2] in (["control"], ["files"]):
        try:
            from devtools.unraid_hosts import configure_trial
            configure_trial()
            remote(*sys.argv[1:])
        except Exception as error:
            # Never put an HTTP exception with a configured URL into the launcher log.
            detail = str(error) if type(error) in (ValueError, RuntimeError) else type(error).__name__
            sys.exit("独立样片已停止：" + detail)
    else:
        main()
