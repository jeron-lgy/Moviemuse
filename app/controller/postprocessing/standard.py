"""Files for the resident library. All paths derive from one persisted download binding."""
from __future__ import annotations

import os
import re
from pathlib import Path

from ...shared.ffmpeg import run_ffprobe
from ...shared.transcode_output import file_identity
from ..catalog import STANDARD_LIBRARY_ID
from .instant_play import (PlaybackLink, metadata_receipt, _directory, _owned_directory, _check,
                           storage_location, moved_storage)
from .identity import output_digest, verify_output

ROOT = Path("/media/moviemuse")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def paths(job):
    run, number = job["run"], job["av"]
    source = Path(job["source"])
    require(re.fullmatch(r"mm(?:std|dev)-[a-f0-9]{16}", run) and STANDARD_LIBRARY_ID.fullmatch(number)
            and not source.anchor and ".." not in source.parts and source.as_posix() == job["source"]
            and not re.search(r'[\\:\x00-\x1f]', job["source"]) and source.suffix.lower() in (".mp4", ".mkv"),
            "下载相对路径异常")
    name = number + source.suffix.lower()
    slot = PlaybackLink(ROOT / "downloads" / run / source, ROOT / "library" / number / name)
    return slot, ROOT / "processing" / "transcode" / run / name


def check_interrupted_directory(product, parts):
    """Accept only retained temporary files from this task's interrupted attempts."""
    parent = product.parent
    _directory(parent.parent)
    require(not os.path.lexists(product), "已存在成品，拒绝重发")
    if not os.path.lexists(parent):
        return
    _directory(parent)
    require(parent.lstat().st_uid == os.geteuid(), "已存在计算目录，拒绝复用")
    for p in parent.iterdir():
        require(re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.part", p.name)
                and p.name in parts and p.lstat().st_nlink == 1
                and file_identity(p) == parts[p.name], "中断临时文件与回执不符")


def source_proof(path, expected=None):
    before = path.lstat().st_ctime_ns
    digest = output_digest(path)
    require(before == path.lstat().st_ctime_ns and (expected is None or digest == expected),
            "原片摘要不符")
    return dict(sha256=digest, source_ctime=before)


def source_changed(path, record):
    # Cache migration changes identity. ctime also catches same-size edits with restored mtime.
    return (record["identity"] != file_identity(path)
            or record.get("source_ctime") != path.lstat().st_ctime_ns)


def plan(slot, job):
    source = slot.source
    _directory(source.parent)
    _directory(slot.target.parent.parent)
    info = source.lstat()
    identity = file_identity(source)
    require(info.st_uid == os.geteuid() and info.st_nlink == 1 and identity["size"] == job["size"]
            and not os.path.lexists(slot.target.parent), "下载文件或新播放目录归属异常")
    videos = [s for s in run_ffprobe(source)["streams"] if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    require(len(videos) == 1 and videos[0]["codec_name"] in ("h264", "hevc"), "不支持此原片编码")
    proof = source_proof(source)
    _check(source, identity, 1)
    return dict(source=str(source), path=str(slot.target), run=job["run"], hash=job["hash"],
                owner=os.urandom(16).hex(), original_codec=videos[0]["codec_name"],
                original_width=videos[0].get("width"), original_height=videos[0].get("height"),
                **proof, identity=identity)


def expose(slot, record):
    """Persist the plan before mkdir. Only this plan may resume after link(2)."""
    folder = slot.target.parent
    _directory(slot.source.parent)
    _directory(folder.parent)
    if not os.path.lexists(folder):
        folder.mkdir(mode=0o750)
        with (folder / ".moviemuse-owner").open("x", encoding="ascii") as stream:
            stream.write(record["owner"])
            stream.flush()
            os.fsync(stream.fileno())
    record = dict(record, folder=_directory(folder))
    if source_changed(slot.source, record):
        identity = file_identity(slot.source)
        record.update(source_proof(slot.source, record["sha256"]))
        record["identity"] = identity
    slot._check_location(record)
    if not os.path.lexists(slot.target):
        require({p.name for p in folder.iterdir()} == {".moviemuse-owner"}, "已有非托管内容")
        _check(slot.source, record["identity"], 1)
        with _owned_directory(folder, record["folder"]) as fd:
            require(not source_changed(slot.source, record), "下载内容有变化")
            os.link(slot.source, slot.target.name, dst_dir_fd=fd, follow_symlinks=False)
            # link(2) changes ctime. Identity, owner and link count are checked below.
            record["source_ctime"] = slot.source.lstat().st_ctime_ns
    return refresh(slot, record)


def refresh(slot, record, *, full=False, change=None, settled=False):
    """Rebind moved files only after caller checks qB and the original job.

    A new inode alone is never proof. Check a private marker, both digests,
    current hard-link topology and all previously accepted metadata.
    """
    updated = dict(record, folder=_directory(slot.target.parent), identity=file_identity(slot.source))
    old = record.get("metadata")
    if old:
        fresh = metadata_receipt(slot.target, os.geteuid(), native=True)
        require({k:v["sha256"] for k,v in fresh["files"].items()} ==
                {k:v["sha256"] for k,v in old["files"].items()}, "刮削文件内容变化")
        updated["metadata"] = fresh
    slot._check_location(updated)
    require(slot.source.lstat().st_uid == os.geteuid() and slot.target.parent.stat().st_uid == os.geteuid(),
            "媒体属主变化")
    if record.get("upgrade"):
        require(record["run"] != record["upgrade"] and change is None, "洗版任务不能复用原片切换逻辑")
        _check(slot.source, updated["identity"], 1)
    elif change is None:
        slot.check_original(updated)
    else:
        _check(slot.source, updated["identity"], 1 if settled else 2)
        if not settled:
            _check(slot.target.with_name(change["backup"]), updated["identity"], 2)
    folder_changed = updated["folder"] != record["folder"]
    # A new cache-backed sidecar can change only the directory view on shfs.
    # The original is still bound to the exact previously hashed inode + ctime.
    if folder_changed and old and record.get("owner") and change is None and not record.get("upgrade"):
        folder_disk = storage_location(slot.target.parent)
        video_disk = storage_location(slot.target)
        if folder_disk and video_disk and folder_disk != video_disk:
            # A small rewrite can complete within the same filesystem tick.
            # Recheck only on an ambiguous directory move. The switch verifies all sizes.
            folder_changed = (updated["identity"]["size"] <= 65536
                              and output_digest(slot.source) != record["sha256"])
    if full or source_changed(slot.source, record) or folder_changed:
        updated.update(source_proof(slot.source, record["sha256"]))
        _check(slot.source, updated["identity"], 1 if settled or record.get("upgrade") else 2)
    return updated


def recover_switch(slot, record, journal, settling=False):
    """Classify a crash on either side of rename. Do not replay an ambiguous operation."""
    for key in ("stage", "backup"):
        require(re.fullmatch(r"\.moviemuse-[0-9a-f]{32}\.part", journal[key]), "临时路径异常")
    backup = slot.target.with_name(journal["backup"])
    stage = slot.target.with_name(journal["stage"])
    caption = slot.target.with_suffix(".zh-CN.srt")
    if file_identity(slot.target) == file_identity(slot.source):
        require(not settling, "已回退，等待复查")
        slot._check_location(record)
        with _owned_directory(slot.target.parent, record["folder"]) as fd:
            linked = os.path.lexists(backup)
            slot.check_original(record, 3 if linked else 2)
            if linked:
                _check(backup, record["identity"], 3)
            _check(stage, journal["product"], 1)
            require(output_digest(stage) == journal["digest"] and output_digest(slot.source) == record["sha256"],
                    "提交前文件内容变化")
            if os.path.lexists(caption):
                require(journal.get("subtitle"), "字幕归属待核对")
                _check(caption, journal["subtitle"]["identity"], 1)
                require(output_digest(caption) == journal["subtitle_digest"], "字幕已变化")
                if not journal["subtitle"].get("retained"):
                    os.unlink(caption.name, dir_fd=fd)
            if linked:
                os.unlink(backup.name, dir_fd=fd)
            os.unlink(stage.name, dir_fd=fd)
        return record, None
    require(not os.path.lexists(stage) and journal.get("subtitle"), "切换回执不完整")
    settled = not os.path.lexists(backup)
    require(not settled or settling, "未发现已登记的回退链接")
    if not settled and slot.source.lstat().st_nlink == 3:
        # shfs can keep the replaced inode alive until a reader releases its handle.
        # Never unlink the hidden name, even if it outlives several polling cycles.
        for entry in slot.target.parent.glob(".fuse_hidden*"):
            if (re.fullmatch(r"\.fuse_hidden[a-fA-F0-9]{16}", entry.name)
                    and file_identity(entry) == file_identity(slot.source) == file_identity(backup)):
                raise BlockingIOError("等待文件系统释放旧播放句柄")
    updated = refresh(slot, record, change=journal, settled=settled)
    location = storage_location(slot.target)
    srt_location = storage_location(caption)
    change = dict(journal, product=file_identity(slot.target), product_ctime=slot.target.lstat().st_ctime_ns,
                  product_location=location or journal.get("product_location", ""),
                  subtitle=dict(journal["subtitle"], identity=file_identity(caption),
                                location=srt_location or journal["subtitle"].get("location", "")), settled=settled)
    for path, old, new, previous, current in (
        (slot.target, journal["product"], change["product"], journal.get("product_location"), location),
        (caption, journal["subtitle"]["identity"], change["subtitle"]["identity"],
         journal["subtitle"].get("location"), srt_location),
    ):
        require(path.lstat().st_uid == os.geteuid() and (new == old or moved_storage(old,new,previous,current)),
                "切换后的文件归属发生变化")
    _check(slot.target, change["product"], 1)
    _check(caption, change["subtitle"]["identity"], 1)
    if change["product"] != journal["product"] or change["product_ctime"] != journal.get("product_ctime"):
        require(output_digest(slot.target) == journal["digest"]
                and change["product_ctime"] == slot.target.lstat().st_ctime_ns, "切换后文件摘要变化")
    require(output_digest(caption) == journal["subtitle_digest"], "切换后文件摘要变化")
    _check(slot.target, change["product"], 1)
    _check(caption, change["subtitle"]["identity"], 1)
    return updated, change


def rebind_caption(slot, old, record, prior):
    """Only after refresh verified the migrated source, hardlinks, private marker and sidecars."""
    if not prior or not prior.get("published"):
        return prior
    path = slot.target.with_suffix(".zh-CN.srt")
    identity = file_identity(path)
    location = storage_location(path)
    if identity != prior["identity"]:
        # A subtitle may remain on cache long after the movie moved. Do not
        # treat an identical same-volume replacement as a cache migration.
        moved = moved_storage(prior["identity"], identity, prior.get("location"), location)
        legacy = ("location" not in prior and old["identity"] != record["identity"]
                  and old["sha256"] == record["sha256"])
        require((moved or legacy) and old["sha256"] == record["sha256"] and prior.get("retained")
                and old["owner"] == record["owner"] and old.get("metadata") and record.get("metadata")
                and old.get("item") and old["item"] == record.get("item") and prior["identity"]["size"] == identity["size"]
                and prior["identity"]["mtime_ns"] == identity["mtime_ns"], "字幕归属与原片不匹配")
        prior = dict(prior, identity=identity)
    slot._caption_check(record, prior, prior["digest"])
    return dict(prior, location=location or prior.get("location", ""))


def accepted(post, task, job, product, *, original_duration=None, decode=None):
    from ...shared.subtitle_service import parse_subtitle_timestamp

    data = task["data"]
    version = post.get_version(data["version_id"]) if job.get("upgrade") else post.active_version(job["av"])
    if job.get("upgrade"):
        require(task["task_type"] == "standard_upgrade" and data.get("upgrade") == job["upgrade"]
                and version and version["status"] == "ready" and version["av_id"] == job["av"],
                "新版本回执不匹配")
    # The staged local copy is always SHA-256 checked. Avoid re-reading both
    # the network product and a moved source when the Worker already verified it.
    bound = (decode and decode.get("status") == "verified" and decode.get("task_id") == task["id"]
             and decode.get("worker_id") == job["worker"] and decode.get("job_id") == data.get("worker_job_id")
             and decode.get("output_sha256") == data["worker_done"]["output_sha256"]
             and decode.get("size") == file_identity(product)["size"])
    require(task["status"] == "completed" and not task["error_code"]
            and data["worker_id"] == job["worker"] and data["instant_play"]["run"] == job["run"]
            and data["source_trash"]["status"] == "skipped" and version and version["codec"] == "av1"
            and version["metadata"]["task_id"] == task["id"] and version["id"] == data["version_id"]
            and version["path"] == task["output_path"] == str(product) and product.resolve(strict=True) == product
            and version["file_size"] == file_identity(product)["size"]
            and (original_duration is not None or bound or verify_output(task, str(product))), "不是本次任务的已验收成品")
    srt = product.with_suffix(".zh-CN.srt")
    validation = version["metadata"].get("subtitle_validation") or {}
    repair = data.get("subtitle_repair")
    if repair:
        require(repair.get("status") == "completed" and repair.get("version_id") == version["id"]
                and repair.get("subtitle_job_id") == data.get("subtitle_job_id")
                and repair.get("path") == str(srt), "字幕补做回执不匹配")
        # Repair keeps the original version metadata. Validate its new, bound file afresh.
        from .validation import MediaValidation
        validation = MediaValidation(lambda p: float(run_ffprobe(Path(p))["format"]["duration"]),
                                     run_ffprobe).validate_subtitle_output(str(srt), video_path=str(product))
    require(version["has_chinese_subtitle"] and validation.get("ok") and validation["path"] == str(srt), "字幕未验收")

    def cues(path):
        require(path.resolve(strict=True) == path and path.stat().st_nlink == 1
                and 0 < path.stat().st_size < 16 * 1024 * 1024, "字幕文件异常")
        raw = path.read_text(encoding="utf-8-sig")
        timeline = [tuple(map(parse_subtitle_timestamp, line.split(" --> ")))
                    for line in raw.splitlines() if " --> " in line]
        require(re.search(r"[\u4e00-\u9fff]", raw) and len(timeline) == validation["cue_count"] > 0
                and all(0 <= start < end <= validation["video_duration"] + .25 for start, end in timeline),
                "字幕内容或时间轴异常")
        if original_duration is not None:
            require(max(end for _, end in timeline) <= original_duration + .25, "字幕超出原片时间轴")
        return timeline

    digest = output_digest(srt)
    require(cues(srt) == cues(srt.with_suffix(".vtt")) and output_digest(srt) == digest, "字幕时间轴不一致")
    return data["worker_done"]["output_sha256"], version["file_size"], digest
