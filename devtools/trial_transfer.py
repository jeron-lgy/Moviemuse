"""Windows SMB transfer for one SSH-confirmed trial. Never edit an existing library directory."""
import os
import re
import shutil
import stat
import threading
from pathlib import Path, PurePosixPath

import httpx

from .unraid_link import CONSOLE, CONSOLE_HOST, MEDIA

DOWNLOADS = Path(rf"\\{CONSOLE_HOST}\media\study3")
LIBRARY = Path(rf"\\{CONSOLE_HOST}\media\study_h265")
SANDBOX = Path(MEDIA)


def regular(root, relative):
    path = root
    for part in relative.parts:
        if (part in (".", "..") or part.endswith((" ", ".")) or re.search(r'[:\\/*?"<>|\x00-\x1f]', part)
                or Path(part).is_reserved()):
            raise ValueError("无效文件名")
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("拒绝链接")
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError("文件无效")
    return path


def copy_new(source, target):
    size = source.stat().st_size
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    if size != target.stat().st_size or size != source.stat().st_size:
        raise ValueError("文件大小已变化")


def transfer(plan, sandbox=SANDBOX, downloads=DOWNLOADS, library=LIBRARY):
    av, run = plan["av"], plan["run"]
    if not re.fullmatch(r"[A-Z0-9]{2,16}-[0-9]{2,8}", av) or not re.fullmatch(r"mmdev-[0-9a-f]{16}", run):
        raise ValueError("实测编号无效")
    relative = PurePosixPath(plan["source"])
    suffix = relative.suffix.lower()
    if relative.is_absolute() or ".." in relative.parts or suffix not in {
            ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".m2ts", ".webm", ".flv", ".mpg", ".mpeg"}:
        raise ValueError("无效视频路径")
    filename = av + suffix
    destination = library / av
    if os.path.lexists(destination):
        raise FileExistsError("正式库已有目标目录")
    if plan["phase"] == "stage":
        source = regular(downloads, PurePosixPath(run) / relative)
        if source.stat().st_size != plan["size"]:
            raise ValueError("下载文件大小不符")
        folder = sandbox / "input" / run
        folder.mkdir()
        copy_new(source, folder / filename)
    elif plan["phase"] == "publish":
        files = [regular(sandbox, PurePosixPath("output", av, name))
                 for name in [filename, av + ".zh-CN.srt", av + ".zh-CN.vtt"]]
        for subtitle in files[1:]:
            text = subtitle.read_text(encoding="utf-8-sig")
            if " --> " not in text or not re.search(r"[\u4e00-\u9fff]", text):
                raise ValueError("未通过中文字幕验收")
        pending = library / ("." + run + ".partial")
        pending.mkdir()
        for src in files[1:] + files[:1]:
            copy_new(src, pending / src.name)
        # Windows rename fails if the target has appeared since the initial check.
        if os.path.lexists(destination):
            raise FileExistsError("正式库目标已存在")
        pending.rename(destination)
    else:
        raise ValueError("无效阶段")


def monitor(link, stop, active):
    receipt = None
    while not stop.is_set():
        try:
            version = httpx.get(CONSOLE + "/__dev_version", timeout=4, trust_env=False).raise_for_status().json()
            if version.get("trial_enabled") and not version.get("resident"):
                plan = link("trial", **(receipt or {}))
                if plan.get("phase") in ("stage", "publish"):
                    key = {k: plan[k] for k in ("run", "task", "phase")}
                    if receipt is None or any(key[k] != receipt[k] for k in key):
                        active.set()
                        try:
                            transfer(plan)
                            receipt = dict(key, ok=True)
                            print("单片传输已验收", key["phase"], flush=True)
                        except (OSError, ValueError) as exc:
                            receipt = dict(key, ok=False)
                            print("单片传输停止", key["phase"], type(exc).__name__, getattr(exc, "winerror", None), flush=True)
                        finally:
                            active.clear()
                        link("trial", **receipt)
                else:
                    receipt = None
        except Exception as exc:
            # Acknowledgements are idempotent. Never repeat a copy after losing a response.
            if receipt:
                print("等待确认传输回执", type(exc).__name__, flush=True)
        stop.wait(15)


def start(link):
    stop, active = threading.Event(), threading.Event()
    thread = threading.Thread(target=monitor, args=(link, stop, active), name="trial-transfer", daemon=True)
    thread.start()
    return stop, active, thread
