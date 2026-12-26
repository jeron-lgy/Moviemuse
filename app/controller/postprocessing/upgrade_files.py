"""Same-directory publication of one enrolled replacement, with independent old video and SRT retained."""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from uuid import uuid4

from . import standard
from .instant_play import (_check, _directory, _owned_directory, check_av1_streams, copy_verified,
                           metadata_receipt, storage_location, moved_storage)
from .standard import require
from .identity import output_digest
from ...shared.ffmpeg import run_ffprobe
from ...shared.transcode_output import file_identity, staging_path


def _live(slot, name):
    return slot.target if name == "video" else slot.target.with_suffix(".zh-CN.srt")


def _folder(slot, parent):
    record = dict(parent["record"],folder=_directory(slot.target.parent),source=str(slot.source))
    fresh = metadata_receipt(slot.target,os.geteuid(),native=True)
    require({k:v["sha256"] for k,v in fresh["files"].items()} ==
            {k:v["sha256"] for k,v in record["metadata"]["files"].items()}, "刮削文件内容变化")
    record["metadata"] = fresh
    slot._check_location(record)
    return record


def inspect_current(slot, parent):
    record = _folder(slot,parent)
    change = parent["change"]
    known = {"video":(change["product"],change["digest"]),
             "caption":(change["subtitle"]["identity"],change["subtitle_digest"])}
    result = {}
    with _owned_directory(slot.target.parent,record["folder"]) as fd:
        for name in os.listdir(fd):
            if Path(name).suffix.lower() in (".srt",".ass",".ssa",".vtt",".sup",".idx",".sub",".mp4",".mkv"):
                require(name in (slot.target.name,_live(slot,"caption").name), "播放目录存在非托管文件")
        for kind,(old,digest) in known.items():
            path = _live(slot,kind)
            info = file_identity(path)
            _check(path, info, 1)
            # shfs can keep the directory inode unchanged and move the subtitle later.
            previous = (change.get("product_location") if kind == "video"
                        else change["subtitle"].get("location"))
            moved = moved_storage(old,info,previous,storage_location(path))
            require(path.lstat().st_uid == os.geteuid() and (info == old or moved)
                    and info["size"] == old["size"] and info["mtime_ns"] == old["mtime_ns"]
                    and output_digest(path) == digest,
                    "旧版视频或字幕已变化")
            _check(path, info, 1)
            result[kind] = dict(old=info,old_digest=digest)
    return result


def plan(slot, job, parent):
    """A replacement is never hardlinked to the live movie. It has its own single-link seeding file."""
    require(job["upgrade"]["run"] == parent["run"] and str(slot.target) == parent["record"]["path"],
            "洗版路径或版本不匹配")
    record = _folder(slot,parent)
    _directory(slot.source.parent)
    info = file_identity(slot.source)
    require(slot.source.lstat().st_uid == os.geteuid() and info["size"] == job["size"]
            and slot.source.lstat().st_nlink == 1, "下载文件或新播放目录归属异常")
    source = run_ffprobe(slot.source)
    old = run_ffprobe(slot.target)
    before,after = (float(x["format"]["duration"]) for x in (old,source))
    require(math.isfinite(after) and after > 0 and abs(before-after) <= 2, "新版时长不同，保留旧版")
    def tracks(probe,kind):
        return [s for s in probe["streams"] if s["codec_type"] == kind
                and not s.get("disposition",{}).get("attached_pic")]
    video, = tracks(source,"video")
    previous, = tracks(old,"video")
    require(video["codec_name"] in ("h264","hevc") and previous["codec_name"] == "av1"
            and video["width"] >= previous["width"] and video["height"] >= previous["height"]
            and len(tracks(source,"audio")) >= len(tracks(old,"audio")), "新版画面或音轨降级")
    proof = standard.source_proof(slot.source)
    require(proof["sha256"] != parent["record"]["sha256"], "原片内容相同")
    _check(slot.source,info,1)
    return dict(record,run=job["run"],hash=job["hash"],upgrade=parent["run"],identity=info,
                original_codec=video["codec_name"],original_width=video["width"],
                original_height=video["height"],**proof)


def prepare(slot, record, product, parent, digest, caption):
    """Stage complete immutable files while the previous edition is still serving requests."""
    require(record.get("upgrade") == parent["run"] and record.get("owner") == parent["record"]["owner"],
            "不是本次托管洗版")
    files = inspect_current(slot,parent)
    require(files["video"]["old_digest"] != digest, "新旧成品内容相同")
    data = {"video":(product,digest),"caption":(product.with_suffix(".zh-CN.srt"),caption)}
    for key,(source,sha) in data.items():
        target = _live(slot,key)
        stage = staging_path(target)
        identity = copy_verified(source,stage,sha)
        slot.repin_stage(record,stage,identity,previous=files["video"]["old"])
        if key == "video":
            check_av1_streams(slot.source,stage)
        files[key].update(stage=stage.name,new=identity,digest=sha,location=storage_location(stage),
                          backup=".moviemuse-"+uuid4().hex+".retained")
    with _owned_directory(slot.target.parent,record["folder"]):
        slot._check_location(record)
    return dict(files=files,digest=digest,product=files["video"]["new"],subtitle_digest=caption,
                product_location=files["video"]["location"],
                subtitle=dict(identity=files["caption"]["new"],digest=caption,location=files["caption"]["location"]))


def _names(slot, change):
    files = change["files"]
    require(set(files) == {"video","caption"} and change["digest"] == files["video"]["digest"]
            and change["subtitle_digest"] == files["caption"]["digest"], "洗版切换记录异常")
    paths = {}
    for key, row in files.items():
        live = _live(slot,key)
        require(re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.part",row["stage"])
                and re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.retained",row["backup"]),
                "洗版临时路径异常")
        paths[key] = live, live.with_name(row["stage"]), live.with_name(row["backup"])
    require(len({p.name for group in paths.values() for p in group}) == 6, "洗版文件不唯一")
    return paths


def _verify(path, identity, digest, links):
    _check(path,identity,links)
    require(output_digest(path) == digest, "切换前后内容不一致")
    _check(path,identity,links)


def _state(slot, change):
    """Classify each rename by inode. Do not accept a replacement just because it has the expected name."""
    states = {}
    for key,(live,stage,backup) in _names(slot,change).items():
        row = change["files"][key]
        if file_identity(live) == row["old"]:
            linked = os.path.lexists(backup)
            _verify(live,row["old"],row["old_digest"],2 if linked else 1)
            if linked:
                _check(backup,row["old"],2)
            if not os.path.lexists(stage):
                states[key]="restored"
            else:
                _verify(stage,row["new"],row["digest"],1)
                states[key]="ready"
        else:
            require(not os.path.lexists(stage), "洗版暂存文件状态不明")
            if backup.lstat().st_nlink == 2:
                for p in backup.parent.glob(".fuse_hidden*"):
                    if re.fullmatch(r"\.fuse_hidden[a-fA-F0-9]{16}", p.name) and file_identity(p) == row["old"]:
                        raise BlockingIOError("等待文件系统释放旧播放句柄")
            _verify(backup,row["old"],row["old_digest"],1)
            _verify(live,row["new"],row["digest"],1)
            states[key]="installed"
    return states


def _restore(fd, slot, change):
    for key,(live,_,backup) in _names(slot,change).items():
        row = change["files"][key]
        if file_identity(live) == row["old"]:
            if os.path.lexists(backup):
                _check(backup,row["old"],2)
                _check(live,row["old"],2)
                os.unlink(backup.name,dir_fd=fd)
            continue
        _check(live,row["new"],1)
        _check(backup,row["old"],1)
        os.replace(backup.name,live.name,src_dir_fd=fd,dst_dir_fd=fd)
        _check(live,row["old"],1)
    os.fsync(fd)


def commit(slot, record, change, idle, *, rollback=False, confirm=False):
    """Recover a partial switch, or restore it. No path supplied by an API request is used here."""
    require(record.get("upgrade") and record.get("owner"), "缺少托管洗版授权")
    slot._check_location(record)
    if not confirm and not idle():
        return "busy"
    names = _names(slot, change)
    with _owned_directory(slot.target.parent,record["folder"]) as fd:
        slot._check_location(record)
        states = _state(slot,change)
        if confirm:
            require(set(states.values()) == {"installed"}, "洗版切换尚未完成")
            return "installed"
        if not idle():
            return "busy"
        if rollback or "restored" in states.values():
            _restore(fd,slot,change)
            return "restored"
        for key,(live,_,backup) in names.items():
            if states[key] == "ready" and not os.path.lexists(backup):
                _check(live,change["files"][key]["old"],1)
                os.link(live.name,backup.name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
        os.fsync(fd)
        # Keep both old files as hidden, journaled rollback files. Only the two
        # stable visible names are replaced. A partial rename can be recognized on restart.
        try:
            slot._check_location(record)
            for key in ("caption","video"):
                if states[key] == "installed":
                    continue
                live,stage,backup = names[key]
                row = change["files"][key]
                _check(live,row["old"],2)
                _check(backup,row["old"],2)
                _check(stage,row["new"],1)
                os.replace(stage.name,live.name,src_dir_fd=fd,dst_dir_fd=fd)
                _check(live,row["new"],1)
        except Exception:
            _restore(fd,slot,change)
            raise
    return "installed"


def retained(slot,change):
    return {key:str(group[2]) for key,group in _names(slot,change).items()}
