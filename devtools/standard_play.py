"""Development-only opt-in subscription runner. Launch from the local checkout."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from devtools.instant_play import (
    CATEGORY, accepted_digest, approved_subtitle, check_category, discover_original, dispatch_one, files,
    publish, receive, request, require, require_library_root, scrape, send, standard_library,
)

BASE = Path("/media/moviemuse")


def checked_paths(plan):
    run, av, relative = plan["run"], plan["av"], Path(plan["source"])
    require(re.fullmatch(r"mmdev-[a-f0-9]{16}", run) and re.fullmatch(r"[A-Z0-9]{2,16}-[0-9]{2,8}", av)
            and str(relative.as_posix()) == plan["source"] and not any(ord(c) < 32 for c in plan["source"])
            and not relative.anchor and ".." not in relative.parts and "\\" not in plan["source"]
            and relative.suffix.lower() in (".mp4", ".mkv") and ":" not in str(relative), "文件计划异常")
    name = av + relative.suffix.lower()
    return (BASE / "downloads" / run / relative, BASE / "library" / av / name,
            Path("/sandbox/input") / run / name, Path("/sandbox/output") / av / name)


def real_files():
    from app.controller.postprocessing.instant_play import PlaybackLink, output_digest, file_identity
    from app.shared.ffmpeg import run_ffprobe

    plan = receive()
    source, target, staged, product = checked_paths(plan)
    require(source.resolve(strict=True) == source and source.lstat().st_nlink == 1
            and source.lstat().st_uid == os.geteuid() and file_identity(source)["size"] == plan["size"]
            and not any(os.path.lexists(p.parent) for p in (target, staged, product)), "未确认独立的下载文件")
    identity = file_identity(source)
    video, = [v for v in run_ffprobe(source)["streams"] if v["codec_type"] == "video"
              and not v.get("disposition", {}).get("attached_pic")]
    require(video["codec_name"] in ("h264", "hevc"), "只支持 H.264 或 HEVC 原片")
    digest = output_digest(source)
    require(request("verified") is True, "当前下载未确认")
    # qB runs as 99:100 with umask 0002. Restrict only this fresh inode
    # before creating a link that will be visible to the separate scraper.
    with source.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        require(stat.st_ino == identity["inode"] and stat.st_nlink == 1 and file_identity(source) == identity
                and stat.st_uid == 99 and stat.st_gid == 100, "原片身份发生变化")
        if stat.st_mode & 0o022:
            os.fchmod(stream.fileno(), stat.st_mode & 0o755)
    slot = PlaybackLink(source, target)
    record = slot.expose(digest)
    record.update(original_codec=video["codec_name"], run=plan["run"])
    send(record)
    require(receive() == "metadata", "元数据请求不匹配")
    send(scrape(slot, record, timeout=300))
    files(source, target, staged, product)


def owned(services, state):
    from app.controller.subscriptions import trial
    post = services.postprocess()
    task = post.get_task(state["task"])
    row = post.get_qb_torrent(state["hash"]) or {}
    av = next((a for a in services.subscriptions().get_subscribed_av() if a["id"] == state["av"]), {})
    current = trial.standard_state()
    require(state.get("standard") and all(current.get(k) == state[k] for k in ("run", "task", "hash", "av"))
            and task and task["id"] == state["task"] and task["task_type"] == "subscription" and task["av_id"] == state["av"]
            and task["torrent_hash"] == av.get("qb_hash") == state["hash"] and row.get("task_id") == task["id"],
            "订阅、任务或下载绑定已变更")
    return task


def wait_for_download():
    from app.controller.subscriptions import trial
    from app.main import controller_services as services, torrent_client

    heartbeat = trial.ROOT / "standard-online"
    require(trial.read().get("phase") == "done" and (trial.ROOT / "eligible.json").is_file(), "未准备标准库")
    failures = 0
    while True:
        state = trial.standard_state()
        if state.get("phase") in (None, "done", "skipped"):
            if Path("/devsrc/active").read_text().strip() != Path.cwd().name:
                heartbeat.unlink(missing_ok=True)
                raise SystemExit(75)
        elif state.get("phase") not in ("checking", "adding", "downloading", "stage"):
            heartbeat.unlink(missing_ok=True)
            raise ValueError("有未完成的单项任务，需核对后再启动")
        heartbeat.touch(mode=0o600)
        if state.get("phase") == "stage":
            owned(services, state)
            return
        if state.get("phase") == "downloading":
            try:
                task = owned(services, state)
                require(task["status"] in ("torrent_pushed", "downloading"), "下载任务状态发生变化")
                trial.poll(state, services, task, torrent_client, trial.check_settings(services, state))
                failures = 0
            except Exception as exc:
                failures += 1
                if failures >= 5:
                    trial.update(state, "held", message="下载状态无法核对，停止派发 " + type(exc).__name__)
            if state["phase"] == "stage":
                return
        time.sleep(8)


def operate(services, state, dispatch, peer):
    import httpx
    from app.controller.jellyfin.library import jellyfin_auth_headers
    from app.controller.jellyfin.playback import JellyfinPlayback
    from app.controller.subscriptions import trial

    post = services.postprocess()
    sub = services.subscriptions()
    number, digest, task_id = state["av"], state["hash"], state["task"]
    config = trial.check_settings(services, state)
    jf = config["jellyfin"]
    source, target, staged, product = checked_paths(state)
    with httpx.Client(base_url=jf["url"], headers=jellyfin_auth_headers(jf), trust_env=False, timeout=25) as client, \
            httpx.Client(base_url=trial.QB + "/api/v2/", trust_env=False, timeout=25,
                         headers={"Authorization": "Bearer " + config["qbittorrent"]["api_key"]}) as qb:
        def verify():
            owned(services, state)
            trial.check_settings(services, state)
            row, = qb.get("torrents/info", params={"hashes": digest}).raise_for_status().json()
            trial.validate_torrent(row, state)
            require(row["private"] and row["progress"] == 1 and row["amount_left"] == 0
                    and row["completed"] == row["size"] and row["state"] in ("stalledUP", "uploading", "queuedUP", "forcedUP")
                    and source.is_relative_to(Path(row["content_path"])), "原片或做种状态发生变化")

        verify()
        check_category(qb, BASE / "downloads" / state["run"] / source.name, CATEGORY)
        uid, = [u["Id"] for u in client.get("/Users").raise_for_status().json() if u["Name"] == jf["username"]]
        gate = JellyfinPlayback(client, number, str(target), uid)
        lid = standard_library(client.get("/Library/VirtualFolders").raise_for_status().json(), target)
        require_library_root(client, lid, target.parent.parent)
        require(state["phase"] == "stage" and not gate.lookup(), "已有播放条目，拒绝接管")
        send({k: state[k] for k in ("av", "run", "source", "size")})
        require(receive() == {"action": "verified"}, "文件回执不匹配")
        verify()
        require(not gate.lookup(), "已存在同番号")
        send(True)
        record = receive()
        require(record["path"] == str(target) and record["source"] == str(source), "播放路径异常")
        trial.update(state, "stage", message="已链接原片，等待 MDC-NG 联网刮削和 Jellyfin 识别")
        send("metadata")
        gate.notify()
        record["metadata"] = receive()
        item = discover_original(gate, state, record)
        record.update(item=item["id"], hash=digest)
        verify()
        post.update_qb_torrent(digest, status="downloaded", completed_at=time.time())
        post.add_event(task_id, "info", "playback_original", "原片可播，已核验 MDC-NG 片号及图片", record)
        require(sub.update_av_download(number, dict(download_status="processing", download_message="原片可播，等待 AV1")),
                "订阅已变化，未派发")
        trial.update(state, "stage", message="原片可播，正在准备 Worker 的独立工作副本")
        request("stage", record=record)
        require(post.update_task(task_id, expected_status="downloading", input_path=str(staged),
                                 needs_subtitle=True, status="waiting_worker", data={"instant_play": record}),
                "任务已变化，拒绝派发")
        trial.update(state, "processing", message="原片可播，等待开发 Worker 转码及生成字幕")
        dispatch_one(services, peer, dispatch, state["worker"], task_id, record, staged, product, verify)
        trial.update(state, "publish", message="正在验收成品，有播放会话时延后切换")
        while True:
            verify()
            proof = accepted_digest(post, task_id, number, state["worker"], record, product)
            caption = approved_subtitle(post, number, product)
            if publish(post, task_id, gate, record, *proof, verify, timeout=300, subtitle=caption):
                break
            while not gate.idle(item["id"]):
                time.sleep(15)
        verify()
        final = gate.lookup(item["id"])
        require(final["codec"] == "av1" and final["size"] == proof[1], "最终影片探测异常")
        now = time.time()
        updated = sub.update_av_download(number, dict(status="in_library", library_status="in_library",
            library_checked_at=now, library_confirmed_at=now, library_confirmation_source="jellyfin",
            jellyfin_item_id=item["id"], jellyfin_item_name=final["title"], jellyfin_path=str(target),
            download_status="completed", download_message="标准库已确认 AV1 和中文字幕，保留原片做种"))
        require(updated and updated["jellyfin_item_id"] == item["id"] and updated["qb_hash"] == digest,
                "已切换，订阅回执待核对")
        trial.update(state, "done", message="已入标准库，保留原片做种")
        send({"action": "exit"})


def remote_standard(role):
    from devtools.unraid_hosts import configure_trial
    configure_trial()
    sys.stdout = sys.stderr
    os.umask(0o027)
    if role == "files":
        return real_files()
    from app.controller.subscriptions import trial
    from app.main import controller_services, task_recovery, api_run_postprocess_task

    if role == "wait":
        return wait_for_download()
    state = trial.standard_state()
    try:
        operate(controller_services, state, api_run_postprocess_task, task_recovery.compute)
    except Exception as exc:
        trial.update(state, "held", message="标准库任务待核对，未自动重试 " + type(exc).__name__)
        controller_services.postprocess().add_event(state["task"], "warning", "playback_review", state["message"])
        raise


def launch():
    from devtools import unraid
    source = Path(__file__)
    shared = source.with_name("instant_play.py").read_text(encoding="utf-8").split('if __name__ == "__main__":')[0]
    program = shared + "\nBASE = " + source.read_text(encoding="utf-8").split("\nBASE = ", 1)[1]
    manifest = json.loads(unraid.remote("read"))
    for name in ("app/controller/postprocessing/instant_play.py", "app/controller/subscriptions/trial.py",
                 "app/controller/subscriptions/api.py", "app/controller/subscription_service.py",
                 "app/controller/subscriptions/acquisition.py", "app/controller/postprocessing/qbittorrent.py",
                 "app/controller/jellyfin/playback.py", "app/controller/postprocessing/activation.py"):
        require(manifest.get(name) == unraid.digest((unraid.ROOT / name).read_bytes()), "开发端服务待同步")
    payload = ("version=" + unraid.digest(unraid.encode(manifest)) + "\nprog=" + shlex.quote(program) + "\n"
               + source.with_suffix(".sh").read_text(encoding="utf-8"))
    subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "unraid", "bash -s"], input=payload.encode(), check=True)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        launch()
    else:
        try:
            remote_standard(sys.argv[1])
        except Exception as exc:
            print(type(exc).__name__, str(exc) if type(exc) == ValueError else "", flush=True, file=sys.stderr)
            sys.exit(1)
