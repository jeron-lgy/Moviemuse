"""One owned playback path. The download is never opened for writing."""
from __future__ import annotations

import math
import os
import re
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ...shared.ffmpeg import run_ffprobe
from ...shared.transcode_output import check_video_streams, file_identity, staging_path
from .identity import output_digest


def _directory(path: Path) -> int:
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("目录包含链接或路径不明确")
    return path.stat().st_ino


def _check(path: Path, expected: dict, links: int) -> None:
    if file_identity(path) != expected or path.lstat().st_nlink != links:
        raise ValueError("文件身份或硬链接数已变化，拒绝替换")


def storage_location(path: Path) -> str:
    """shfs reports the backing disk per file. A directory can span multiple disks."""
    try:
        raw = os.getxattr(path, "system.LOCATION", follow_symlinks=False).decode("ascii")
    except (AttributeError, OSError, UnicodeError):
        return ""
    return raw if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", raw) else ""


def moved_storage(old, current, previous_location, location):
    """Extra evidence only. Callers must still check locks, ownership, links and content."""
    return bool(previous_location and location and previous_location != location
                and old["device"] == current["device"] and old["inode"] != current["inode"]
                and old["size"] == current["size"] and old["mtime_ns"] == current["mtime_ns"])


@contextmanager
def _owned_directory(path: Path, inode: int):
    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if (info.st_ino != inode or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise ValueError("播放目录不独占")
        yield fd
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_verified(source: Path, dest: Path, sha256: str) -> dict:
    """For sandbox input and hidden staging only. Never copy as a link fallback."""
    _directory(source.parent)
    _directory(dest.parent)
    before = file_identity(source)
    with source.open("rb") as reader, dest.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 4 * 1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())
    result = file_identity(dest)
    stamp = dest.lstat().st_ctime_ns
    if before != file_identity(source) or output_digest(dest) != sha256 or dest.lstat().st_ctime_ns != stamp:
        raise ValueError("传输摘要不匹配")
    _check(dest, result, 1)
    return result


def metadata_receipt(video: Path, writer_uid: int, *, native: bool = False) -> dict:
    """Read only fixed local sidecar names from one new movie directory."""
    _directory(video.parent)
    result = {}
    for name in (video.stem + ".nfo", "poster.jpg", "thumb.jpg", "fanart.jpg"):
        path = video.with_name(name)
        if native and name.endswith(".jpg"):
            options = [video.with_name(prefix + name) for prefix in ("", video.stem + "-", video.stem + "_")]
            matches = [p for p in options if os.path.lexists(p)]
            if not matches:
                raise FileNotFoundError(name)
            if len(matches) != 1:
                raise ValueError("同一类型的刮削图片不唯一")
            path, = matches
        identity = file_identity(path)
        _check(path, identity, 1)
        if path.lstat().st_uid != writer_uid or identity["size"] > 16 * 1024 * 1024:
            raise ValueError("刮削文件来源或大小异常")
        digest = output_digest(path)
        with path.open("rb") as stream:
            if path.suffix == ".nfo":
                raw = stream.read()
                if b"<!DOCTYPE" in raw.upper():
                    raise ValueError("不接受外部文档声明")
                movie = ET.fromstring(raw.decode("utf-8-sig"))
                title = movie.findtext("title") or ""
                if (movie.tag != "movie" or movie.findtext("num") != video.stem
                        or not title.startswith(video.stem + " ")):
                    raise ValueError("NFO 与当前影片不匹配")
            elif stream.read(3) != b"\xff\xd8\xff":
                raise ValueError("刮削图片格式异常")
        _check(path, identity, 1)
        result[path.name] = dict(identity=identity, sha256=digest)
    receipt = dict(files=result, writer=writer_uid, title=title)
    if native:
        receipt["native"] = True
    return receipt


def aligned_clocks(original, product):
    """Judge timing relative to each container's origin. Remuxing can reset absolute PTS."""
    def clocks(info):
        fmt = info["format"]
        origin = float(fmt.get("start_time", 0))
        values = [float(fmt["duration"])]
        for kind in ("video", "audio"):
            stream = next((s for s in info["streams"] if s["codec_type"] == kind
                           and not s.get("disposition", {}).get("attached_pic")), None)
            if stream is not None:
                values.append(float(stream.get("start_time", origin)) - origin)
        return values

    try:
        left, right = clocks(original), clocks(product)
    except (ValueError, KeyError, TypeError):
        return False
    return len(left) == len(right) and all(math.isfinite(a) and math.isfinite(b) and abs(a-b) <= .25
                                          for a,b in zip(left, right))


def check_av1_streams(source: Path, stage: Path, *, align_caption=False) -> float:
    original, product = run_ffprobe(source), run_ffprobe(stage)
    duration = float(original["format"]["duration"])
    check = check_video_streams(stage, product, "av1", lambda: duration)

    def streams(info, kind):
        return [s for s in info["streams"] if s["codec_type"] == kind
                and not s.get("disposition", {}).get("attached_pic")]

    video, = streams(original, "video")
    if (not check["ok"] or not duration > 0 or abs(check["duration"] - duration) > 2
            or (check["width"], check["height"]) != (video["width"], video["height"])
            or len(streams(product, "audio")) < len(streams(original, "audio"))):
        raise ValueError("AV1 编码、时长、画面尺寸或音轨验收失败")
    if align_caption and not aligned_clocks(original, product):
        raise ValueError("原片字幕时间轴不匹配")
    return duration


def validate_av1(source: Path, stage: Path) -> None:
    """Standalone sample path without a paired Worker."""
    check_av1_streams(source, stage)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(stage),
                    "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"], check=True, timeout=21600)


@dataclass(frozen=True)
class PlaybackLink:
    source: Path
    target: Path

    def expose(self, sha256: str, *, prepare: Callable[[], None] | None = None) -> dict:
        """Reserve a fresh directory; even an existing link to this source is not ours."""
        _directory(self.source.parent)
        _directory(self.target.parent.parent)
        identity = file_identity(self.source)
        _check(self.source, identity, 1)
        if output_digest(self.source) != sha256:
            raise ValueError("下载源摘要不匹配")
        self.target.parent.mkdir(mode=0o750)
        folder = _directory(self.target.parent)
        if prepare:
            prepare()
            _check(self.source, identity, 1)
            if (_directory(self.target.parent) != folder or any(self.target.parent.iterdir())
                    or output_digest(self.source) != sha256):
                raise ValueError("准备刮削期间播放目录或原片发生变化")
        os.link(self.source, self.target, follow_symlinks=False)
        record = dict(source=str(self.source), path=str(self.target), sha256=sha256,
                      identity=identity, folder=folder)
        self.check_original(record)
        return record

    def _check_location(self, record: dict) -> None:
        _directory(self.source.parent)
        if (str(self.source) != record["source"] or str(self.target) != record["path"]
                or _directory(self.target.parent) != record["folder"]
                or self.source == self.target):
            raise ValueError("托管播放目录或路径发生变化")
        metadata = record.get("metadata")
        if record.get("owner"):
            marker = self.target.parent / ".moviemuse-owner"
            info = marker.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_size != 32 or marker.read_text("ascii") != record["owner"]):
                raise ValueError("播放目录归属标记不符")
        if metadata and metadata_receipt(self.target, metadata["writer"], native=metadata.get("native", False)) != metadata:
            raise ValueError("已确认的影片元数据发生变化")

    @contextmanager
    def allow_sidecars(self, record: dict, writer_uid: int):
        """Let a distinct, unprivileged scraper add siblings without altering the video."""
        self.check_original(record)
        video = self.source.lstat()
        if (writer_uid in (0, os.geteuid(), video.st_uid)
                or video.st_mode & 0o022 or video.st_uid != os.geteuid()
                or self.target.parent.parent.stat().st_mode & 0o022):
            raise ValueError("刮削账号与做种源未隔离")
        with _owned_directory(self.target.parent, record["folder"]) as fd:
            if os.listdir(fd) != [self.target.name]:
                raise ValueError("新播放目录含有其他文件")
            original = stat.S_IMODE(os.fstat(fd).st_mode)
            try:
                # The sticky bit protects the link. The source must already
                # be group-read-only when the scraper gets directory access.
                os.fchmod(fd, 0o3770)
                if stat.S_IMODE(os.fstat(fd).st_mode) != 0o3770:
                    raise ValueError("文件系统未保留目录保护位")
                yield
            finally:
                os.fchmod(fd, original)
            if stat.S_IMODE(os.fstat(fd).st_mode) != original:
                raise ValueError("播放目录未恢复权限")
            self.check_original(record)
            if output_digest(self.source) != record["sha256"]:
                raise ValueError("原地刮削后视频有变化")

    def check_original(self, record: dict, links: int = 2) -> None:
        self._check_location(record)
        _check(self.source, record["identity"], links)
        _check(self.target, record["identity"], links)

    def _caption_check(self, record, proof, digest, links=1):
        path = self.target.with_suffix(".zh-CN.srt")
        if (not record.get("owner") or proof.get("owner") != record["owner"]
                or proof.get("digest") != digest or proof.get("run") != record["run"]
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError("字幕归属与原片不匹配")
        _check(path, proof["identity"], links)
        if path.lstat().st_uid != os.geteuid() or output_digest(path) != digest:
            raise ValueError("已发布字幕有变化")
        _check(path, proof["identity"], links)

    def repin_stage(self, record, stage, identity, *, previous=None):
        """The first file created on cache can change the shfs parent while the original stays on disk."""
        folder = self.target.parent
        inode = _directory(folder)
        if inode == record["folder"]:
            return
        volume = storage_location(stage)
        movie_volume = storage_location(self.target)
        if (not record.get("owner") or not record.get("metadata") or stage.parent != folder
                or not re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.part", stage.name)
                or not volume or not movie_volume or volume == movie_volume
                or storage_location(folder) != volume or stage.lstat().st_uid != os.geteuid()):
            raise ValueError("暂存后无法核对播放目录")
        updated = dict(record, folder=inode)
        with _owned_directory(folder, inode):
            _check(stage, identity, 1)
            if previous is None:
                self.check_original(updated)
            else:
                if not updated.get("upgrade"):
                    raise ValueError("旧版托管任务不匹配")
                self._check_location(updated)
                _check(self.source, updated["identity"], 1)
                _check(self.target, previous, 1)
            if updated.get("source_ctime") != self.source.lstat().st_ctime_ns:
                raise ValueError("验收后原片或成品发生变化")
            record["folder"] = inode

    def publish_caption(self, record, srt, digest, checkpoint, prior=None):
        """Commit only our private staged inode, including after a crash between link and unlink."""
        self.check_original(record)
        path = self.target.with_suffix(".zh-CN.srt")
        if not record.get("owner") or not record.get("run"):
            raise ValueError("字幕发布缺少托管记录")
        def guard(fd):
            self.check_original(record)
            if any(Path(n).suffix.lower() in (".srt",".ass",".ssa",".vtt",".sub",".idx",".sup")
                   and (not prior or n != path.name) for n in os.listdir(fd)):
                raise ValueError("已有非本任务字幕，拒绝覆盖")
        if not prior:
            with _owned_directory(path.parent, record["folder"]) as fd:
                guard(fd)
                stage = staging_path(path)
                identity = copy_verified(srt, stage, digest)
                prior = dict(identity=identity, digest=digest, run=record["run"], owner=record["owner"],
                             stage=stage.name, retained=True, location=storage_location(stage))
                os.fsync(fd)
                checkpoint(prior)
            # Release the old descriptor before opening the new cache-backed
            # directory. The checkpoint still pins the exact private file.
            self.repin_stage(record, stage, identity)
        with _owned_directory(path.parent, record["folder"]) as fd:
            guard(fd)
            if (not re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.part", prior["stage"])
                    or prior["digest"] != digest or prior["owner"] != record["owner"]
                    or prior["run"] != record["run"] or not prior.get("retained")):
                raise ValueError("字幕归属与原片不匹配")
            stage = path.with_name(prior["stage"])
            if os.path.lexists(stage):
                linked = os.path.lexists(path)
                _check(stage, prior["identity"], 2 if linked else 1)
                if output_digest(stage) != digest or prior.get("published"):
                    raise ValueError("字幕临时文件已变化")
                if not linked:
                    self.check_original(record)
                    os.link(stage.name, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                self._caption_check(record, prior, digest, 2)
                _check(stage, prior["identity"], 2)
                os.unlink(stage.name, dir_fd=fd)
            self._caption_check(record, prior, digest)
            return dict(prior, published=True, location=storage_location(path))

    def switch(self, record: dict, product: Path, digest: str, idle: Callable[[], bool],
               *, subtitle_digest: str = "", checkpoint: Callable[[dict], None] | None = None,
               verified_decode: dict | None = None, published_caption: dict | None = None) -> dict | None:
        """Recheck the live session after expensive validation. No unlink-then-rename."""
        self.check_original(record)
        if not idle():
            return None
        if verified_decode is not None and (
                verified_decode.get("status") != "verified" or verified_decode.get("output_sha256") != digest
                or verified_decode.get("size") != product.stat().st_size or not record.get("owner")):
            raise ValueError("算力端验收与成品不匹配")
        if published_caption:
            if not published_caption.get("published") or not published_caption.get("retained"):
                raise ValueError("字幕尚未发布")
            self._caption_check(record, published_caption, subtitle_digest)
        stage = staging_path(self.target)
        new = copy_verified(product, stage, digest)
        stamp = stage.lstat().st_ctime_ns
        self.repin_stage(record, stage, new)
        if verified_decode is None:
            validate_av1(self.source, stage)
        else:
            check_av1_streams(self.source, stage)
        # refresh() has an identity + ctime bound source digest. A move or a
        # same-length edit with restored mtime must still force a full recheck.
        unchanged = (verified_decode is not None and record.get("source_ctime") == self.source.lstat().st_ctime_ns
                     and file_identity(self.source) == record["identity"])
        if ((not unchanged and output_digest(self.source) != record["sha256"]) or stage.lstat().st_ctime_ns != stamp
                or (verified_decode is None and output_digest(stage) != digest)):
            raise ValueError("验收后原片或成品发生变化")
        self.check_original(record)
        _check(stage, new, 1)
        if not idle():
            _check(stage, new, 1)
            stage.unlink()
            return None

        # Pin the directory on Linux. Use a same-directory hidden original for rollback
        # even when the download is supplied through a separate read-only mount.
        backup = staging_path(self.target)
        location = storage_location(stage)
        with _owned_directory(self.target.parent, record["folder"]) as fd:
            self.check_original(record)
            subtitle = self.target.with_suffix(".zh-CN.srt")
            if published_caption:
                self._caption_check(record, published_caption, subtitle_digest)
            elif subtitle_digest and os.path.lexists(subtitle):
                raise ValueError("已存在同名字幕，拒绝覆盖")
            if checkpoint:
                checkpoint(dict(backup=backup.name, stage=stage.name, product=new, digest=digest, product_location=location,
                                subtitle_digest=subtitle_digest, subtitle=published_caption))
            if unchanged and record["source_ctime"] != self.source.lstat().st_ctime_ns:
                raise ValueError("验收后原片或成品发生变化")
            os.link(self.target.name, backup.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            caption = published_caption
            try:
                if subtitle_digest and not published_caption:
                    temp = staging_path(subtitle)
                    receipt = copy_verified(product.with_suffix(".zh-CN.srt"), temp, subtitle_digest)
                    os.link(temp.name, subtitle.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                    os.unlink(temp.name, dir_fd=fd)
                    caption = {"identity": receipt, "digest": subtitle_digest, "location": storage_location(subtitle)}
                    _check(subtitle, receipt, 1)
                _check(backup, record["identity"], 3)
                _check(stage, new, 1)
                if stage.lstat().st_ctime_ns != stamp:
                    raise ValueError("待切换成品已变化")
                self.check_original(record, 3)
                if published_caption:
                    self._caption_check(record, published_caption, subtitle_digest)
                if checkpoint:
                    checkpoint(dict(backup=backup.name, stage=stage.name, product=new, digest=digest, product_location=location,
                                    subtitle_digest=subtitle_digest, subtitle=caption))
                os.replace(stage.name, self.target.name, src_dir_fd=fd, dst_dir_fd=fd)
            except Exception:
                if caption and not caption.get("retained"):
                    _check(subtitle, caption["identity"], 1)
                    os.unlink(subtitle.name, dir_fd=fd)
                self.check_original(record, 3)
                _check(backup, record["identity"], 3)
                os.unlink(backup.name, dir_fd=fd)
                raise
        return {"backup": backup.name, "product": new, "digest": digest, "subtitle": caption}

    def settle(self, record: dict, change: dict, *, rollback: bool = False) -> bool:
        """Return False only while FUSE is holding the replaced original open."""
        self._check_location(record)
        name = change["backup"]
        if not re.fullmatch(r"\.moviemuse-[a-f0-9]{32}\.part", name):
            raise ValueError("回退路径无效")
        backup = self.target.with_name(name)
        with _owned_directory(self.target.parent, record["folder"]) as fd:
            self._check_location(record)
            _check(self.target, change["product"], 1)
            if self.source.lstat().st_nlink == 3 and file_identity(self.source) == record["identity"]:
                # shfs temporarily renames an open destination to .fuse_hidden*.
                # Never remove it or accept an extra link. A later attempt must
                # still verify both identities and exactly two remaining links.
                for entry in os.listdir(fd):
                    if not re.fullmatch(r"\.fuse_hidden[a-fA-F0-9]{16}", entry):
                        continue
                    try:
                        if file_identity(self.target.with_name(entry)) == record["identity"]:
                            return False
                    except FileNotFoundError:
                        continue
            _check(self.source, record["identity"], 2)
            _check(backup, record["identity"], 2)
            if output_digest(self.source) != record["sha256"] or output_digest(self.target) != change["digest"]:
                raise ValueError("切换后内容已变化，请核对")
            _check(self.source, record["identity"], 2)
            _check(backup, record["identity"], 2)
            _check(self.target, change["product"], 1)
            caption = change.get("subtitle")
            subtitle = self.target.with_suffix(".zh-CN.srt")
            if caption:
                _check(subtitle, caption["identity"], 1)
                if output_digest(subtitle) != caption["digest"]:
                    raise ValueError("已发布字幕被修改，保留回退链接")
            if rollback:
                os.replace(backup.name, self.target.name, src_dir_fd=fd, dst_dir_fd=fd)
                if caption and not caption.get("retained"):
                    _check(subtitle, caption["identity"], 1)
                    os.unlink(subtitle.name, dir_fd=fd)
                self.check_original(record)
            else:
                os.unlink(backup.name, dir_fd=fd)
        return True
