"""Standard subscription preflight and compatibility with isolated manual trials.

The controller owns the state. The file transfer process can only return receipts
through the paired SSH channel. An ambiguous add must never be retried automatically.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath
from uuid import uuid4

import httpx
from fastapi import HTTPException

from ...shared.transcode_output import file_identity
from ..catalog import STANDARD_LIBRARY_ID
from ..jellyfin.library import find_jellyfin_matches, jellyfin_auth_headers
from ..postprocessing.downloads import QB_DONE_STATES, pick_main_video_file
from ..postprocessing.qbittorrent import qb_torrent_files
from ..worker_results import local_step_active
from . import resident
from . import release_policy

ROOT = Path(os.getenv("APP_DATA_DIR", "/data")) / ".single-trial"
STATE = ROOT / "state.json"
LOCK = threading.RLock()
LIBRARY = "/media/study_h265"
SANDBOX = Path("/sandbox")
QB = f"http://{IPv4Address(os.getenv('MOVIEMUSE_DEV_QB_HOST', '192.0.2.7'))}:8089"
DUPLICATE_HOLD = "Jellyfin 已存在同番号，停止入库"


def read():
    if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") != "1" or os.getenv("MOVIEMUSE_INSTANCE_ID") != "unraid-dev":
        return {}
    return json.loads(STATE.read_bytes()) if STATE.is_file() else {}


def downloader(default):
    if not read():
        return default
    return json.loads((ROOT / "downloader.json").read_bytes())


def write_json(path, data):
    tmp = path.with_name(path.name + "." + uuid4().hex)
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def update(state, phase, **changes):
    with LOCK:
        state.update(changes, phase=phase)
        if state.get("resident"):
            resident.save(state)
            return
        write_json(ROOT / "standard.json" if state.get("standard") else STATE, state)


def standard_state():
    path = ROOT / "standard.json"
    if read().get("phase") != "done":
        return {}
    return json.loads(path.read_bytes()) if path.is_file() else {}


def standard_online():
    heartbeat = ROOT / "standard-online"
    try:
        return heartbeat.is_file() and 0 <= time.time() - heartbeat.stat().st_mtime < 45
    except FileNotFoundError:
        return False


def available_state():
    if resident.production():
        return dict(standard=True, resident=True, phase="armed", created=time.time(),
                    run="mmstd-" + uuid4().hex[:16], worker=os.getenv("MOVIEMUSE_WORKER_ID", ""),
                    excluded=[], excluded_hashes=[])
    old = read()
    if old.get("phase") != "done":
        return old
    current = standard_state()
    if current and current["phase"] not in ("done", "skipped"):
        return current
    if resident.enabled():
        return dict(standard=True, resident=True, phase="armed", created=time.time(), run="mmdev-" + uuid4().hex[:16],
                    worker=old["worker"], library_id=old["library_id"], jellyfin_url=old["jellyfin_url"],
                    excluded=old["excluded"], excluded_hashes=old["excluded_hashes"])
    if not standard_online():
        return current or old
    return dict(standard=True, phase="armed", run="mmdev-" + uuid4().hex[:16],
                worker=old["worker"], library_id=old["library_id"], jellyfin_url=old["jellyfin_url"],
                excluded=old["excluded"], excluded_hashes=old["excluded_hashes"],
                message="标准库已就绪，逐片确认下载。原片保留做种，验收后切换 AV1。")


def existing_allowed(row, state, eligible):
    return bool(row and (row["id"] not in state["excluded"] or row["id"] in eligible)
                and STANDARD_LIBRARY_ID.fullmatch(row["id"])
                and not any(row.get(k) for k in ("qb_hash", "jellyfin_item_id", "jellyfin_path", "downloaded_at",
                                                 "library_confirmed_at"))
                and not (row.get("wash") or {}).get("task_id")
                and (row.get("wash") or {}).get("status") not in ("requested", "downloading", "error")
                and row.get("library_status") != "in_library" and row.get("status") != "in_library"
                and row.get("download_status", "") in ("", "skipped", "not_found", "dedupe_error"))


def eligible_ids():
    path = ROOT / "eligible.json"
    return set(json.loads(path.read_bytes())) if path.is_file() else set()


def library_scope(folders):
    """Jellyfin may expose the same physical movie root in several views."""
    root = PurePosixPath("/media/moviemuse")
    locations = {PurePosixPath(loc) for f in folders for loc in f["Locations"]}
    return {p for p in locations if root.is_relative_to(p) or p.is_relative_to(root)} == {root / "library"}


def check_standard(av, services, state):
    post = services.postprocess()
    if post.tasks_for_av(av) or post.list_versions(av):
        raise HTTPException(409, "该番号有历史任务或版本，拒绝接管")
    config = check_settings(services, state)
    if state.get("resident"):
        from ..postprocessing.standard import ROOT as media
        if os.path.lexists(media / "library" / av):
            raise HTTPException(409, "已存在播放目录，拒绝接管")
        qb = config["qbittorrent"]
        with httpx.Client(base_url=qb["url"].rstrip("/") + "/api/v2/", headers={"Authorization": "Bearer " + qb["api_key"]},
                          trust_env=False, timeout=20) as client:
            rows = client.get("torrents/info").raise_for_status().json()
            if not isinstance(rows, list) or any(matches_title(av, {"title": str(row.get("name", "")) + " " +
                    str(row.get("content_path", ""))}) for row in rows):
                raise HTTPException(409, "qB 中已有同番号下载，拒绝接管")
    if post.get_settings()["external_qb_trash_source_enabled"]:
        raise HTTPException(409, "未关闭源文件回收")
    jf = config["jellyfin"]
    # Use the same authorized network settings as the subscription preflight.
    with httpx.Client(base_url=jf["url"], headers=jellyfin_auth_headers(jf), timeout=12) as client:
        folders = client.get("/Library/VirtualFolders").raise_for_status().json()
        if not library_scope(folders):
            raise HTTPException(409, "标准库目录范围异常")
        if client.get("/Items", params={"SearchTerm": av, "Recursive": "true", "Limit": 1,
                "IncludeItemTypes": "Movie,Video,Episode", "CollapseBoxSetItems": "false"}).raise_for_status().json()["TotalRecordCount"]:
            raise HTTPException(409, "Jellyfin 已有同番号，未下载")
    return config


def public(state=None):
    state = read() if state is None else state
    if not state:
        return None
    return {k: state.get(k, "") for k in ("phase", "av", "message")}


def guard_active(av):
    if any(j["av"] == av for j in resident.active()):
        raise HTTPException(409, "标准库正在处理此订阅")
    state = standard_state()
    if state.get("av") == av and state.get("phase") not in ("done", "skipped"):
        raise HTTPException(409, "该订阅有标准库任务，请在任务完成后操作")


def subscription_view(services, records):
    """Read the single bound task for display. The global task poller stays off."""
    state = available_state()
    if not state:
        return None
    if state.get("resident"):
        return resident.view(services, records, state)
    info = public(state)
    if state.get("standard"):
        info["standard"] = True
        if state["phase"] == "armed":
            eligible = eligible_ids()
            for row in records:
                row["standard_available"] = existing_allowed(row, state, eligible)
    return overlay(services, records, state, info)


def overlay(services, records, state, info):
    from .library import subscription_task_download_state

    phase = state["phase"]
    if phase not in {"downloading", "stage", "processing", "publish", "indexing", "held"}:
        return info
    row = next((r for r in records if r["id"] == state["av"]), None)
    if not row or not state.get("task") or not state.get("hash") or row.get("qb_hash") != state["hash"]:
        return info
    task = services.postprocess().get_task(state["task"])
    if (not task or task["av_id"] != state["av"] or task["task_type"] != "subscription"
            or task["torrent_hash"] != state["hash"] or row.get("display_status") == "in_library"):
        return info
    status = task["status"]
    data = task["data"]
    label = info["message"]
    progress = None
    if phase == "downloading":
        progress = data.get("qb_progress")
        label = "qB 下载中"
    elif phase == "processing" and status != "completed":
        label = (subscription_task_download_state(status) or ("", label))[1]
        if status == "transcoding":
            progress = ((data.get("worker_sync") or {}).get("progress") or {}).get("progress")
        elif status == "subtitle_processing":
            subtitle = data.get("subtitle_status") or {}
            progress = subtitle.get("progress")
            if subtitle.get("status") == "translating":
                label = "正在翻译字幕"
    if isinstance(progress, (float, int)) and 0 <= progress <= 1:
        label += f" {progress:.1%}"
    info["message"] = label
    row["download_status"] = {"downloading": "downloading", "held": "error"}.get(phase, "processing")
    row["download_message"] = label
    row["needs_attention"] = phase == "held" or bool(state.get("lookup_after"))
    return info


def matches_title(av_id, item):
    end = r"(?![A-Z0-9])" if "-" not in av_id else r"(?![0-9])"
    return bool(re.search(r"(?<![A-Z0-9])" + re.escape(av_id) + end,
                          str(item.get("title", "")), re.IGNORECASE))


def eligible_state(av_id, service, *, existing=False):
    if getattr(service, "download_blocked", lambda _: False)(av_id) is True:
        raise HTTPException(409, "已列入不再下载，请先在媒体库解除")
    state = available_state()
    if state.get("resident"):
        guard_active(av_id)
    if state.get("phase") != "armed":
        raise HTTPException(409, "单片实测尚未启用或已使用")
    if not STANDARD_LIBRARY_ID.fullmatch(av_id) or ("-" not in av_id and not state.get("resident")):
        raise HTTPException(400, "单片实测需要明确的番号")
    if existing:
        row = next((r for r in service.get_subscribed_av() if r["id"] == av_id), None)
        if not state.get("standard") or not existing_allowed(row, state, eligible_ids()):
            raise HTTPException(409, "该订阅已有绑定、入库记录或历史任务")
    elif av_id in state["excluded"] or service.is_av_subscribed(av_id):
        raise HTTPException(409, "已有订阅或历史任务，请选一个新番号")
    if state.get("standard"):
        return state
    heartbeat = ROOT / ".trial-online"
    if not heartbeat.exists() or time.time() - heartbeat.stat().st_mtime > 90:
        raise HTTPException(409, "文件传输端未连接，请启动 Windows 双端开发环境")
    return state


def preflight(av_id, services):
    """Read-only hint for the dialog. Submission still reserves and checks afresh."""
    state = eligible_state(av_id, services.subscriptions())
    try:
        jf = check_settings(services, state)["jellyfin"]
    except (ValueError, KeyError, OSError) as exc:
        raise HTTPException(409, "标准库配置未就绪，暂不可下载") from exc
    try:
        matches = find_jellyfin_matches(av_id, "", jf, raise_errors=True)
    except RuntimeError as exc:
        raise HTTPException(502, f"查重失败，已暂停下载。{exc}") from exc
    result = {"in_library": bool(matches)}
    if state.get("resident"):
        values = release_policy.load()["settings"]
        result.update(resident=True, release_strategy=release_policy.PRESETS[values["preset"]][0],
                      release_order=values["order"], resolution_first=values["preset"]=="quality",
                      watch_future=values["automatic"] and av_id not in values["protect"])
    return result


def reserve(av_id, service, *, existing=False, services=None, automatic=False):
    with LOCK:
        state = eligible_state(av_id, service, existing=existing)
        if state.get("standard"):
            try:
                check_standard(av_id, services, state)
            except (httpx.HTTPError, OSError, KeyError, ValueError) as exc:
                raise HTTPException(502, "标准库连接或配置异常，未推送下载") from exc
        if state.get("resident"):
            state["automatic"] = automatic
            config = release_policy.load()
            if config["cohort"] and av_id not in config["settings"]["protect"]:
                # Only a new subscription may opt in. A later search of that same
                # still-unbound subscription retains its original consent.
                if not existing or any(j["av"] == av_id and j.get("watch_id") == config["cohort"]
                                       and j["phase"] == "skipped" for j in resident.jobs()):
                    state["watch_id"] = config["cohort"]
            if automatic and (not resident.automatic() or av_id not in resident.enrolled()):
                raise HTTPException(409, "自动订阅已暂停")
        update(state, "checking", av=av_id, message="正在查重和筛选资源")
        return state


def execute(state, download, services):
    try:
        result = download()
        if state.get("resident") and state["phase"] == "checking" and not state.get("hash"):
            update(state, "skipped", message="本次未推送，保留原订阅")
        elif state.get("standard") and state["phase"] in ("checking", "adding"):
            update(state, "skipped" if state["phase"] == "checking" else "held",
                   message="未完成推送，请核对订阅与任务记录")
        elif state["phase"] == "checking":
            update(state, "armed", message=str(result.get("message") or "未创建下载，请换一个新番号"))
    except Exception as exc:
        if state.get("resident") and state["phase"] == "checking" and not state.get("hash"):
            created = services.postprocess().tasks_for_av(state["av"])
            update(state, "held" if created else "skipped",
                   message="推送前异常，请核对任务" if created else "推送前检查异常，下轮复查")
            if not created:
                services.subscriptions().update_av_download(state["av"], dict(
                    download_status="skipped", download_message="推送前检查异常，下轮复查"))
        elif state.get("standard") and state["phase"] in ("checking", "adding"):
            update(state, "held", message="单项下载异常，停止自动重试")
        elif state["phase"] == "checking":
            update(state, "armed", message="检查失败，未推送下载")
        services.log("error", "subscription", "单片检查失败", {"error": type(exc).__name__})


def check_settings(services, state):
    config = services.system_settings().get()
    config["qbittorrent"] = downloader(config["qbittorrent"])
    qb, jf = config["qbittorrent"], config["jellyfin"]
    post = services.postprocess().get_settings()
    if resident.production():
        from ..postprocessing.standard import ROOT as media
        # Bind each download to its own services, including when the Worker is offline.
        # Credentials stay in the system settings, never in the journal.
        if (not state.get("resident") or not state.get("standard") or not qb.get("api_key")
                or not qb.get("url") or not jf.get("dedupe_enabled") or not jf.get("api_key")
                or not jf.get("url") or not jf.get("library_id") or not jf.get("username")
                or post["download_dir"] != (media / "downloads").as_posix()
                or post["output_dir"] != (media / "processing/transcode").as_posix()
                or not post["auto_transcode_enabled"] or not post["auto_subtitle_enabled"]
                or post["target_codec"] != "av1" or post["external_qb_adopt_enabled"]
                or post["external_qb_trash_source_enabled"] or post["worker_auto_run"]):
            raise ValueError("请核对标准库路径、qB、Jellyfin、转码和做种保护设置")
        for key, value in (("qb_url", qb["url"].rstrip("/")), ("jellyfin_url", jf["url"]),
                           ("library_id", jf["library_id"])):
            if state.setdefault(key, value) != value:
                raise ValueError("标准库任务绑定的服务已变化")
        return config
    if (qb["url"].rstrip("/") != QB or qb["save_path"].rstrip("/") != "/media/study3"
            or qb["category"] != "study3" or not jf.get("dedupe_enabled")
            or not jf.get("api_key") or jf["url"] != state["jellyfin_url"]
            or jf["library_id"] != state["library_id"] or not jf["library_id"]
            or post["download_dir"] != "/sandbox/input" or post["output_dir"] != "/sandbox/output"
            or not post["auto_transcode_enabled"] or not post["auto_subtitle_enabled"]
            or post["target_codec"] != "av1" or post["external_qb_adopt_enabled"]
            or post["worker_auto_run"] or services.subscriptions().get_settings()["poll_enabled"]):
        raise ValueError("单片实测配置已变化，停止处理")
    return config


def download_config(services, state, task):
    kind = "standard_upgrade" if state.get("resident") and state.get("upgrade") else "subscription"
    if state["phase"] != "checking" or task["av_id"] != state["av"] or task["task_type"] != kind:
        raise RuntimeError("实测任务不匹配")
    qb = check_settings(services, state)["qbittorrent"]
    if state.get("standard"):
        if state.get("resident"):
            if not resident.ready(state):
                raise ValueError("当前任务已变更")
        elif not standard_online() or standard_state().get("run") != state["run"]:
            raise ValueError("标准库文件进程未就绪")
        return dict(qb, save_path="/media/moviemuse/downloads/" + state["run"],
                    category="moviemuse-new", tags="")
    return dict(qb, save_path="/media/study3/" + state["run"])


def worker_retry(task, services, compute):
    """Only an explicit retry may resume this failed transcode, never acquisition."""
    state = read()
    if not state or state.get("task") != task["id"]:
        return None
    if (state.get("phase") != "held" or task["status"] != "failed" or task["error_code"] != "worker_failed"
            or task["task_type"] != "subscription" or not state.get("source")
            or task["av_id"] != state["av"] or task["torrent_hash"] != state["hash"]
            or task["data"].get("trial") != state["run"] or task["data"].get("worker_id") != state["worker"]):
        raise HTTPException(409, "当前单片任务不满足转码重试条件")
    av = state["av"]
    filename = av + PurePosixPath(state["source"]).suffix.lower()
    source = SANDBOX / "input" / state["run"] / filename
    output = SANDBOX / "output" / av / filename
    try:
        check_settings(services, state)
        identity = file_identity(source)
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(409, "实测配置或输入文件已变化，未重试") from exc
    qb = services.postprocess().get_qb_torrent(state["hash"]) or {}
    if (str(source) != task["input_path"] or source.resolve() != source or identity["size"] != state["size"]
            or identity != task["data"].get("source_identity") or task["output_path"] != str(output)
            or os.path.lexists(output) or not services.subscriptions().is_av_subscribed(av)
            or qb.get("task_id") != task["id"] or qb.get("status") != "downloaded"):
        raise HTTPException(409, "输入、成品或种子绑定已变化，未重试")
    peer = compute.status()
    if not peer.get("online") or peer.get("worker_id") != state["worker"]:
        raise HTTPException(409, "原开发 Worker 未就绪")
    return state


def standard_tags_match(tags, state):
    """Labels never grant ownership. Reject contradictory historical run markers."""
    run = state.get("run")
    if not isinstance(tags, str) or not isinstance(run, str) or not re.fullmatch(r"mm(?:dev|std)-[0-9a-f]{16}", run):
        return False
    if not tags:
        return True
    parts = [part.strip(" ") for part in tags.split(",")]
    if not all(part and part.isprintable() for part in parts) or len(set(parts)) != len(parts):
        return False
    markers = [part for part in parts if re.fullmatch(r"mm(?:dev|std)-[0-9a-f]{16}", part, re.I)]
    return not markers or markers == [run]


def validate_torrent(item, state):
    standard = state.get("standard")
    root = PurePosixPath("/media/moviemuse/downloads" if standard else "/media/study3") / state["run"]
    content = PurePosixPath(item.get("content_path") or ".")
    if (not state.get("hash") or item.get("hash", "").lower() != state["hash"]
            or not standard_tags_match(item.get("tags"), state)
            or item.get("category") != ("moviemuse-new" if standard else "study3")
            or (standard and item.get("auto_tmm") is not False)
            or PurePosixPath(item.get("save_path", "")) != root
            or ".." in content.parts or (item.get("content_path") and not content.is_relative_to(root))):
        raise ValueError("qB 任务标识或下载目录不匹配，拒绝接管")
    return root


def owns_staged_task(task, state=None):
    state = read() if state is None else state
    return bool(state and state.get("task") == task.get("id") and task.get("task_type") == "subscription"
                and state.get("av") == task.get("av_id") and state.get("hash") == task.get("torrent_hash")
                and state["run"] == task.get("data", {}).get("trial"))


def bound_source_path(state, post):
    """Only this trial's verified download can also appear in the monitored Jellyfin library."""
    qb = post.get_qb_torrent(state["hash"]) or {}
    if (qb.get("task_id") != state["task"] or qb.get("status") != "downloaded" or qb.get("progress") != 1
            or not re.fullmatch(r"mm(?:dev|std)-[0-9a-f]{16}", state["run"])):
        raise ValueError("下载记录已变化，停止入库")
    root = validate_torrent(dict(qb, hash=qb.get("torrent_hash", "")), state)
    source = PurePosixPath(state["source"])
    content = PurePosixPath(qb.get("content_path") or ".")
    if (source.is_absolute() or ".." in source.parts or not source.name or not content.is_relative_to(root)
            or not (root / source).is_relative_to(content)):
        raise ValueError("下载源文件路径不匹配，停止入库")
    return str(root / source)


def retry_publication(task, services):
    """Recheck an already encoded product, without dispatching a job or repeating a file transfer."""
    with LOCK:
        state = read()
        if (state.get("phase") != "held" or state.get("message") != DUPLICATE_HOLD
                or not owns_staged_task(task, state) or task["status"] != "completed" or task.get("error_code")
                or (ROOT / ".trial-publish.json").exists()):
            return False
        try:
            check_settings(services, state)
            download = bound_source_path(state, services.postprocess())
        except (KeyError, OSError, ValueError) as exc:
            raise HTTPException(409, "单片下载绑定或配置已变化，未重新验收") from exc
        subs = services.subscriptions()
        av = next((item for item in subs.get_subscribed_av() if item["id"] == state["av"]), None)
        if not av or av.get("qb_hash") != state["hash"]:
            raise HTTPException(409, "订阅已变化，未重新验收")
        if av.get("jellyfin_path") == download:
            subs.update_av_download(state["av"], dict(
                status="pending", library_status="not_in_library", library_confirmed_at=0,
                library_confirmation_source="", jellyfin_item_id="", jellyfin_item_name="", jellyfin_path="",
                download_status="processing", download_message="下载源文件已识别，等待正式库成品确认",
            ))
        update(state, "processing", message="重新核对成品和正式库目录")
        return True


def poll(state, services, task, torrent_client, config):
    endpoint = config["qbittorrent"].get("url", QB).rstrip("/")
    post = services.postprocess()
    digest = state["hash"]

    def query(client, method):
        r = client.get(endpoint + "/api/v2/torrents/info", params={"hashes": digest})
        r.raise_for_status()
        rows = r.json()
        if not rows and time.time() - state["started"] < 120:
            return
        if len(rows) != 1:
            raise ValueError("未找到唯一的新种子")
        item = rows[0]
        root = validate_torrent(item, state)
        progress = float(item["progress"])
        content = item.get("content_path") or ""
        post.update_qb_torrent(digest, progress=progress, state=item["state"], status="downloading",
                               content_path=content, size=int(item.get("size") or 0))
        if not post.update_task(task["id"], status="downloading", expected_status=task["status"],
                                data={"qb_progress": progress, "qb_state": item["state"], "content_path": content}):
            return
        if progress < 1 or item["state"] not in QB_DONE_STATES or not content:
            return
        files = qb_torrent_files(client, endpoint, digest)
        if not files:
            raise RuntimeError("未读取到下载文件")
        chosen = pick_main_video_file(files, state["av"], content)
        if not chosen or not chosen["size"]:
            raise ValueError("没有匹配该番号的主视频，未派发")
        path = PurePosixPath(chosen["path"])
        rel = path.relative_to(root)
        if ".." in rel.parts or "\\" in str(rel) or ":" in str(rel):
            raise ValueError("下载路径不合法")
        if state.get("resident") and "-" not in state["av"] and not matches_title(state["av"], {"title":path.name}):
            raise ValueError("主视频与完整番号不匹配")
        message = ("正在核验洗版片源，旧版保持可播" if state.get("upgrade")
                   else "正在核验下载源并建立播放硬链接" if state.get("standard")
                   else "正在复制下载成品，保留做种源文件")
        update(state, "stage", source=str(rel), size=chosen["size"], message=message)

    torrent_client.with_qbittorrent_client(endpoint, config["qbittorrent"], query, timeout=12)


def receive(state):
    receipt = ROOT / (".trial-" + state["phase"] + ".json")
    if not receipt.exists():
        return False
    payload = json.loads(receipt.read_bytes())
    if any(payload[k] != state[k] for k in ("run", "task", "phase")):
        raise ValueError("文件传输回执与任务不匹配")
    if not payload["ok"]:
        raise ValueError("传输失败或目标已存在，未覆盖任何已有文件。请检查 Windows 传输日志")
    return True


def transfer(request):
    """Only called by the SSH development entrypoint."""
    if resident.enabled():
        return {}
    state = read()
    if not state:
        return {}
    (ROOT / ".trial-online").touch(mode=0o600)
    if state["phase"] not in ("stage", "publish"):
        return {"phase": state["phase"]}
    if "ok" in request and request.get("phase") == state["phase"]:
        if not all(request.get(k) == state[k] for k in ("run", "task")):
            raise ValueError("过期回执")
        write_json(ROOT / (".trial-" + state["phase"] + ".json"),
                   {k: request[k] for k in ("run", "task", "phase", "ok")})
    return {k: state[k] for k in ("run", "task", "av", "phase", "source", "size")}


def library_matches(state, post, jf):
    """Keep an unavailable lookup distinct from an empty library, including after publication."""
    if state.get("lookup_after", 0) > time.time():
        return None
    try:
        matches = find_jellyfin_matches(state["av"], "", jf, raise_errors=True, include_sources=True)
    except RuntimeError as exc:
        where = "成品已写入，等待确认" if state["phase"] == "indexing" else "已暂停写入正式库"
        text = f"{where}。{exc}，一分钟后仅重试查重"
        changed = state.get("message") != text
        update(state, state["phase"], message=text, lookup_after=time.time() + 60)
        if changed:
            post.add_event(state["task"], "warning", "trial_lookup_error", text)
        return None
    if state.pop("lookup_after", None) is not None:
        post.add_event(state["task"], "info", "trial_lookup_recovered", "Jellyfin 查重已恢复")
        if state["phase"] == "indexing":
            update(state, "indexing", message="成品已写入，等待 Jellyfin 确认")
    return matches


def indexed_product(match, final, size):
    """Jellyfin creates the item before the media stream probe has finished."""
    if not match.get("id") or match.get("path") != final:
        return False
    subs = {str(PurePosixPath(final).with_suffix(ext)) for ext in (".zh-CN.srt", ".zh-CN.vtt")}
    for source in match.get("sources", []):
        if source.get("Path") != final or source.get("Size") != size:
            continue
        streams = source.get("MediaStreams") or []
        video = any(s.get("Type") == "Video" and s.get("Codec") == "av1" for s in streams)
        external = {s.get("Path") for s in streams if s.get("Type") == "Subtitle" and s.get("IsExternal")}
        if video and subs <= external:
            return True
    return False


def tick(services, torrent_client, dispatch, compute):
    state = read()
    if state.get("phase") not in {"downloading", "stage", "processing", "publish", "indexing"}:
        return
    post = services.postprocess()
    subs = services.subscriptions()
    av = state["av"]
    task = post.get_task(state["task"])
    try:
        if (not task or task["av_id"] != av or task["torrent_hash"] != state["hash"]
                or task["task_type"] != "subscription" or not subs.is_av_subscribed(av)
                or (post.get_qb_torrent(state["hash"]) or {}).get("task_id") != task["id"]):
            raise ValueError("实测绑定已变化，停止处理")
        config = check_settings(services, state)
        jf = config["jellyfin"]
        if task["status"] in {"ignored", "failed", "conflict", "expired", "cancelled", "cancel_pending"}:
            raise ValueError("任务已停止，请在任务中心检查")
        phase = state["phase"]
        if phase == "downloading":
            if task["status"] in ("torrent_pushed", "downloading"):
                poll(state, services, task, torrent_client, config)
            return
        filename = av + PurePosixPath(state["source"]).suffix.lower()
        path = SANDBOX / "input" / state["run"] / filename
        output = SANDBOX / "output" / av / filename
        final = str(PurePosixPath(LIBRARY) / av / filename)
        if phase == "stage":
            if not receive(state):
                return
            if path.resolve() != path or path.stat().st_size != state["size"] or output.parent.exists():
                raise ValueError("输入文件不匹配或已有开发成品")
            post.update_qb_torrent(state["hash"], status="downloaded", completed_at=time.time())
            if not post.update_task(task["id"], expected_status="downloading", status="ready_to_run",
                                    input_path=str(path), needs_subtitle=True, data={"trial": state["run"]}):
                raise ValueError("任务状态已变化，未派发")
            post.add_event(task["id"], "info", "downloaded", "单片下载完成，源文件保留做种")
            update(state, "processing", message="等待开发 Worker 转码和生成字幕")
            return
        if phase == "processing":
            if task["status"] in {"ready_to_run", "waiting_worker"}:
                status = compute.status()
                if status.get("online") and status.get("worker_id") == state["worker"]:
                    dispatch(task["id"])
                return
            if task["status"] != "completed" or local_step_active(task["id"]):
                return
            version = post.active_version(av)
            if (not owns_staged_task(task, state) or task.get("error_code") or task["output_path"] != str(output)
                    or not version or version["path"] != str(output) or not version["has_chinese_subtitle"]
                    or version["codec"] != "av1" or task["data"].get("worker_id") != state["worker"]):
                raise ValueError("视频、字幕或 Worker 身份未通过验收，未写入正式库")
            matches = library_matches(state, post, jf)
            if matches is None:
                return
            source = bound_source_path(state, post)
            if any(m.get("path") != source or any(s.get("Path") != source or s.get("Size") != state["size"]
                   for s in m.get("sources", [])) for m in matches):
                raise ValueError(DUPLICATE_HOLD)
            if matches:
                post.add_event(task["id"], "info", "trial_source_seen", "Jellyfin 仅命中本次做种源文件，继续验收成品")
            update(state, "publish", product_size=output.stat().st_size, message="验收通过，正在写入正式库")
            return
        if phase == "publish":
            if not receive(state):
                return
            update(state, "indexing", message="成品已写入，等待 Jellyfin 确认")
            post.add_event(task["id"], "info", "trial_published", "已写入新目录，等待 Jellyfin 识别")
            try:
                with httpx.Client(timeout=15) as client:
                    client.post(jf["url"].rstrip("/") + "/Library/Media/Updated",
                                headers=jellyfin_auth_headers(jf),
                                json={"Updates": [{"Path": path, "UpdateType": "Created"}
                                                  for path in (final, str(PurePosixPath(final).parent))]}).raise_for_status()
            except httpx.HTTPError:
                post.add_event(task["id"], "warning", "trial_indexing", "单文件通知失败，等待媒体库自动识别")
            return
        matches = library_matches(state, post, jf)
        if matches is None:
            return
        size = state.get("product_size") or output.stat().st_size
        match = next((m for m in matches if indexed_product(m, final, size)), None)
        waiting = "Jellyfin 已发现成品，等待 AV1 视频和两条中文字幕识别完成"
        if not match and any(m.get("path") == final for m in matches) and state["message"] != waiting:
            update(state, "indexing", message=waiting)
        if match:
            now = time.time()
            subs.update_av_download(av, dict(status="in_library", library_status="in_library", library_checked_at=now,
                library_confirmed_at=now, library_confirmation_source="jellyfin", jellyfin_item_id=match["id"],
                jellyfin_item_name=match["name"], jellyfin_path=final, download_status="completed",
                download_message="单片实测完成，Jellyfin 已确认新文件"))
            post.add_event(task["id"], "info", "trial_confirmed", "Jellyfin 已确认新文件")
            update(state, "done", message="已入正式库，Jellyfin 已确认")
    except ValueError as exc:
        update(state, "held", message=str(exc) if not isinstance(exc, json.JSONDecodeError) else "回执格式异常")
        if task:
            post.add_event(task["id"], "warning", "trial_held", state["message"])
