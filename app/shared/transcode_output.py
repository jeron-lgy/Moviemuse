"""Shared video checks and fail-closed publication of staged FFmpeg output."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

from .ffmpeg import probe_video_end


_MUXERS = {
    ".mkv": "matroska", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov",
    ".ts": "mpegts", ".m2ts": "mpegts", ".mts": "mpegts", ".webm": "webm",
    ".avi": "avi", ".mpg": "mpeg", ".mpeg": "mpeg", ".wmv": "asf", ".flv": "flv",
}


def staging_path(output: Path) -> Path:
    # Neither a media extension nor a client-controlled job id belongs in this name.
    return output.with_name(f".moviemuse-{uuid.uuid4().hex}.part")


def stage_command(command: list[str], temporary: Path, output: Path) -> list[str]:
    if command.count(str(temporary)) != 1:
        raise ValueError("FFmpeg 模板必须将 {output} 作为独立输出路径")
    args = [arg for arg in command if arg not in {"-y", "-n"}]
    index = args.index(str(temporary))
    last_input = max((i for i, arg in enumerate(args[:index]) if arg == "-i"), default=-1)
    if "-f" not in args[last_input + 1:index]:
        muxer = _MUXERS.get(output.suffix.lower(), output.suffix[1:].lower())
        if not muxer:
            raise ValueError("缺少输出容器格式")
        args[index:index] = ["-f", muxer]
    return [args[0], "-n", *args[1:]]


def file_identity(path: Path) -> dict[str, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise ValueError("转码输出不是非空普通文件")
    return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def output_digest(path: Path, cancelled: Callable[[], bool] | None = None, *,
                  progress: Callable[[float], None] | None = None) -> str:
    """Content proof portable between Windows shares and controller mounts."""
    before = file_identity(path)
    digest = hashlib.sha256()
    read = 0
    with path.open("rb") as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            if cancelled and cancelled():
                raise ValueError("已取消成品校验")
            digest.update(chunk)
            if progress:
                read += len(chunk)
                progress(min(.999, read / before["size"]))
    if before != file_identity(path):
        raise ValueError("计算内容摘要时成品发生变化")
    return digest.hexdigest()


def published_output_matches(job: dict[str, Any]) -> bool:
    identity = job.get("publication")
    if not isinstance(identity, dict) or not identity.get("inode"):
        return False
    try:
        return file_identity(Path(job["output_path"])) == identity
    except (OSError, ValueError):
        return False


def publish_output(temporary: Path, output: Path, identity: dict[str, int]) -> None:
    if file_identity(temporary) != identity:
        raise ValueError("校验后临时文件发生变化，已停止发布")
    if os.name == "nt":
        os.rename(temporary, output)  # Windows rename never replaces an existing file.
        return
    # POSIX rename would overwrite another writer's output. Require a no-clobber link.
    os.link(temporary, output)
    try:
        temporary.unlink()
        fd = os.open(output.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        logging.getLogger(__name__).warning("成品已发布，临时文件清理或目录同步失败", exc_info=True)


def check_video_streams(
    output: Path, probe: dict[str, Any], target_codec: str, get_source_duration: Callable[[], float],
) -> dict[str, Any]:
    video_streams = [item for item in probe.get("streams", []) if item.get("codec_type") == "video" and not item.get("disposition", {}).get("attached_pic")]
    if not video_streams:
        return {"ok": False, "reason": "ffprobe 未找到视频流", "path": str(output), "probe": probe}
    codec_name = str(video_streams[0].get("codec_name") or "").lower()
    expected = {"h265": "hevc", "hevc": "hevc", "av1": "av1"}.get(str(target_codec or "").lower(), "")
    if expected and codec_name != expected:
        return {"ok": False, "reason": f"视频编码不匹配，期望 {expected}，实际 {codec_name}", "path": str(output), "codec_name": codec_name}
    duration = 0.0
    try:
        duration = float(probe.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if not math.isfinite(duration) or duration <= 0:
        return {"ok": False, "reason": "视频时长无效", "path": str(output), "codec_name": codec_name}
    width = int(video_streams[0].get("width") or 0)
    height = int(video_streams[0].get("height") or 0)
    if width < 64 or height < 64:
        return {
            "ok": False,
            "reason": "视频分辨率异常",
            "path": str(output),
            "codec_name": codec_name,
            "duration": duration,
            "width": width,
            "height": height,
        }
    info = output.stat()
    payload = {"file_size": info.st_size, "mtime": info.st_mtime}
    if int(payload.get("file_size") or 0) < 4096:
        return {
            "ok": False,
            "reason": "视频文件大小异常",
            "path": str(output),
            "codec_name": codec_name,
            "duration": duration,
            "file_size": payload.get("file_size"),
        }
    source_duration = get_source_duration()
    if source_duration > 0:
        tolerance = max(2.0, source_duration * 0.1)
        delta = abs(duration - source_duration)
        if delta > tolerance:
            return {
                "ok": False,
                "reason": "输出时长与源文件差异过大",
                "path": str(output),
                "codec_name": codec_name,
                "duration": duration,
                "source_duration": source_duration,
                "duration_delta": delta,
                "duration_tolerance": tolerance,
            }
    # Only seek containers with a reliable clock. Raw streams and MPEG-TS may wrap timestamps.
    container = probe.get("format") or {}
    if set(str(container.get("format_name") or "").split(",")) & {"matroska", "webm", "mov", "mp4", "m4a"}:
        track = video_streams[0]
        try:
            stream_duration = float(track.get("duration") or 0)
            if stream_duration > 0:
                expected_end = float(track.get("start_time") or 0) + stream_duration
            else:
                expected_end = float(container.get("start_time") or 0) + duration
            if not math.isfinite(expected_end):
                raise ValueError("invalid timestamp")
            end = probe_video_end(output, int(track["index"]), expected_end)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
            return {"ok": False, "reason": "无法验证视频片尾，文件可能损坏或不完整", "path": str(output)}
        payload["last_video_timestamp"] = end
        if end < expected_end - min(3.0, max(0.25, duration * 0.02)):
            return {"ok": False, "reason": "实际视频帧未到达标称片尾", "path": str(output),
                    "last_video_timestamp": end, "expected_end": expected_end}
    payload.update({
        "ok": True,
        "path": str(output),
        "codec_name": codec_name,
        "duration": duration,
        "source_duration": source_duration,
        "width": width,
        "height": height,
    })
    return payload
