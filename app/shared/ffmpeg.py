"""FFmpeg commands, stream parsing, timestamps and media probing."""

from __future__ import annotations

import codecs
import json
import math
import os
import queue
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .runtime import WINDOWS_CREATE_NO_WINDOW


FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
FFMPEG_TIME_RE = re.compile(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
FFMPEG_FRAME_RE = re.compile(r"frame=\s*(\d+)")
FFMPEG_FPS_RE = re.compile(r"fps=\s*([0-9.]+)")
FFMPEG_SPEED_RE = re.compile(r"speed=\s*([0-9.]+x|N/A)")
FFMPEG_BITRATE_RE = re.compile(r"bitrate=\s*([^\s]+)")
FFMPEG_SIZE_RE = re.compile(r"size=\s*([^\s]+)")


def ffmpeg_timestamp_seconds(match: re.Match[str] | None) -> float:
    if not match:
        return 0.0
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def clamp_progress(value: float) -> float:
    return max(0.0, min(1.0, value))


def format_duration_seconds(value: float) -> str:
    seconds = max(0, int(value))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def parse_ffmpeg_progress_line(line: str, duration: float) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    duration_match = FFMPEG_DURATION_RE.search(line)
    if duration_match:
        parsed_duration = ffmpeg_timestamp_seconds(duration_match)
        if parsed_duration > 0:
            fields["duration"] = parsed_duration
            duration = parsed_duration
    time_match = FFMPEG_TIME_RE.search(line)
    if time_match:
        processed = ffmpeg_timestamp_seconds(time_match)
        fields["processed_seconds"] = processed
        if duration > 0:
            fields["progress"] = clamp_progress(processed / duration)
            fields["progress_percent"] = round(fields["progress"] * 100, 1)
    patterns = {
        "frame": FFMPEG_FRAME_RE,
        "fps": FFMPEG_FPS_RE,
        "speed": FFMPEG_SPEED_RE,
        "bitrate": FFMPEG_BITRATE_RE,
        "size": FFMPEG_SIZE_RE,
    }
    for key, pattern in patterns.items():
        match = pattern.search(line)
        if match:
            value: Any = match.group(1)
            if key == "frame":
                value = int(value)
            elif key == "fps":
                value = float(value)
            fields[key] = value
    if fields:
        fields["last_progress_line"] = line
    return fields


def read_process_stream(stream: Any, chunks: "queue.Queue[str | None]") -> None:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    stream_is_binary = False
    try:
        while True:
            chunk = stream.read(1)
            if not chunk:
                break
            if isinstance(chunk, bytes):
                stream_is_binary = True
                chunk = decoder.decode(chunk)
                if not chunk:
                    continue
            chunks.put(chunk)
        if stream_is_binary:
            tail = decoder.decode(b"", final=True)
            if tail:
                chunks.put(tail)
    finally:
        try:
            stream.close()
        except Exception:
            pass
        chunks.put(None)


def transcode_progress_message(job: dict[str, Any]) -> str:
    parts: list[str] = []
    processed = float(job.get("processed_seconds") or 0)
    duration = float(job.get("duration") or 0)
    if processed and duration:
        parts.append(f"{format_duration_seconds(processed)} / {format_duration_seconds(duration)}")
    if job.get("fps") not in (None, ""):
        parts.append(f"{job.get('fps')} fps")
    if job.get("speed"):
        parts.append(str(job.get("speed")))
    if job.get("frame"):
        parts.append(f"frame {job.get('frame')}")
    return " · ".join(parts) or str(job.get("last_progress_line") or "")


def append_tail(current: str, chunk: str, limit: int = 4000) -> str:
    return f"{current}{chunk}"[-limit:]


def windows_filetime_from_ns(timestamp_ns: int) -> int:
    return timestamp_ns // 100 + 11644473600 * 10000000


def windows_filetime_struct(timestamp_ns: int) -> Any:
    import ctypes
    from ctypes import wintypes

    ticks = windows_filetime_from_ns(timestamp_ns)
    filetime = wintypes.FILETIME()
    filetime.dwLowDateTime = ticks & 0xFFFFFFFF
    filetime.dwHighDateTime = ticks >> 32
    return filetime


def copy_windows_file_times(source_stat: os.stat_result, target_path: Path) -> bool:
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.SetFileTime.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.SetFileTime.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    file_write_attributes = 0x0100
    file_share_read = 0x00000001
    file_share_write = 0x00000002
    file_share_delete = 0x00000004
    open_existing = 3
    file_attribute_normal = 0x00000080
    invalid_handle_value = wintypes.HANDLE(-1).value

    handle = kernel32.CreateFileW(
        str(target_path),
        file_write_attributes,
        file_share_read | file_share_write | file_share_delete,
        None,
        open_existing,
        file_attribute_normal,
        None,
    )
    if handle == invalid_handle_value:
        raise OSError(ctypes.get_last_error(), f"打开文件设置时间失败: {target_path}")
    try:
        creation_time = windows_filetime_struct(source_stat.st_ctime_ns)
        access_time = windows_filetime_struct(source_stat.st_atime_ns)
        write_time = windows_filetime_struct(source_stat.st_mtime_ns)
        ok = kernel32.SetFileTime(
            handle,
            ctypes.byref(creation_time),
            ctypes.byref(access_time),
            ctypes.byref(write_time),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), f"设置文件时间失败: {target_path}")
        return True
    finally:
        kernel32.CloseHandle(handle)


def copy_transcode_output_timestamps(source_path: str | Path, target_path: str | Path) -> dict[str, Any]:
    source = Path(source_path)
    target = Path(target_path)
    result: dict[str, Any] = {
        "ok": False,
        "source_path": str(source),
        "target_path": str(target),
        "creation_time_copied": False,
    }
    if not source.exists():
        result["error"] = "源文件不存在"
        return result
    if not target.exists():
        result["error"] = "输出文件不存在"
        return result

    source_stat = source.stat()
    os.utime(target, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    result.update(
        {
            "ok": True,
            "source_mtime": source_stat.st_mtime,
            "target_mtime": target.stat().st_mtime,
        }
    )
    if os.name == "nt":
        try:
            result["creation_time_copied"] = copy_windows_file_times(source_stat, target)
        except Exception as exc:
            result["creation_time_error"] = str(exc)
    return result


def normalize_target_codec(value: Any) -> str:
    codec = str(value or "av1").strip().lower()
    if codec in {"h265", "hevc", "x265"}:
        return "h265"
    return "av1"


def default_encoder_for_codec(target_codec: str) -> str:
    codec = normalize_target_codec(target_codec)
    if codec == "av1":
        return os.getenv("TRANSCODE_AV1_ENCODER", "av1_nvenc")
    return os.getenv("TRANSCODE_H265_ENCODER", "libx265")


def encoder_codec_family(encoder: str) -> str:
    value = str(encoder or "").strip().lower()
    if not value:
        return ""
    if "av1" in value or value in {"libsvtav1", "libaom-av1"}:
        return "av1"
    if "hevc" in value or "h265" in value or "x265" in value:
        return "h265"
    return ""


def encoder_matches_codec(target_codec: str, encoder: str) -> bool:
    family = encoder_codec_family(encoder)
    return not family or family == normalize_target_codec(target_codec)


def normalize_transcode_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload or {})
    codec = normalize_target_codec(normalized.get("target_codec"))
    encoder = str(normalized.get("target_encoder") or "").strip()
    if not encoder or not encoder_matches_codec(codec, encoder):
        encoder = default_encoder_for_codec(codec)
    normalized["target_codec"] = codec
    normalized["target_encoder"] = encoder
    return normalized


def transcode_encoder(target_codec: str, target_encoder: str = "") -> str:
    custom = str(target_encoder or "").strip()
    if custom and encoder_matches_codec(target_codec, custom):
        return custom
    return default_encoder_for_codec(target_codec)


def transcode_quality_flag(encoder: str) -> str:
    if encoder in {"av1_qsv", "hevc_qsv"}:
        return "-global_quality"
    return "-cq" if encoder.endswith("_nvenc") or encoder in {"av1_nvenc", "hevc_nvenc"} else "-crf"


def build_ffmpeg_preview(settings_payload: dict[str, Any], input_path: str = "<输入文件>", output_path: str = "<输出文件>") -> str:
    settings_payload = normalize_transcode_settings_payload(settings_payload)
    target_codec = str(settings_payload.get("target_codec") or "av1")
    encoder = str(settings_payload.get("target_encoder") or transcode_encoder(target_codec))
    crf = str(settings_payload.get("crf") or 36)
    preset = str(settings_payload.get("preset") or "p1")
    preset_flag = str(settings_payload.get("preset_flag") or "-preset")
    quality_flag = transcode_quality_flag(encoder)
    return f'ffmpeg -hide_banner -nostdin -i "{input_path}" -c:v {encoder} {preset_flag} {preset} {quality_flag} {crf} -c:a copy "{output_path}" -y'


def _nvdec_options(input_path: str, encoder: str) -> list[str]:
    """Allow a tested Windows GPU to keep decoded frames on device for NVENC."""
    if (os.getenv("MOVIEMUSE_NVDEC", "").strip() != "1" or not encoder.endswith("_nvenc")
            or os.getenv("TRANSCODE_FFMPEG_EXTRA", "").strip()):
        return []
    try:
        probe = run_ffprobe(Path(input_path))
        video, = (s for s in probe["streams"] if s.get("codec_type") == "video")
        codec = video.get("codec_name")
        width, height = int(video["width"]), int(video["height"])
        if (codec not in {"h264", "hevc"} or video.get("pix_fmt") not in {"yuv420p", "yuv420p10le"}
                or codec == "h264" and video.get("pix_fmt") != "yuv420p"
                or not 128 <= width <= 4096 or not 128 <= height <= 4096 or width % 2 or height % 2
                or video.get("field_order") != "progressive" or video.get("disposition", {}).get("attached_pic")
                or video.get("tags", {}).get("rotate") or any("rotation" in s for s in video.get("side_data_list", []))):
            return []
    except (OSError, KeyError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        return []
    return ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]


def transcode_ffmpeg_command(job: dict[str, Any]) -> list[str]:
    job = normalize_transcode_settings_payload(job)
    ffmpeg = os.getenv("FFMPEG_BIN", "ffmpeg")
    input_path = str(job.get("input_path") or "")
    output_path = str(job.get("output_path") or "")
    target_codec = str(job.get("target_codec") or "av1")
    encoder = transcode_encoder(target_codec, str(job.get("target_encoder") or ""))
    crf = str(job.get("crf") or 36)
    preset = str(job.get("preset") or "p1")
    preset_flag = str(job.get("preset_flag") or "-preset")
    quality_flag = transcode_quality_flag(encoder)
    custom_template = str(job.get("ffmpeg_custom_template") or "").strip()
    if bool(job.get("ffmpeg_custom_enabled")) and custom_template:
        if "{input}" not in custom_template or "{output}" not in custom_template:
            raise RuntimeError("自定义 FFmpeg 模板必须包含 {input} 和 {output}")
        try:
            values = dict(
                input=input_path,
                output=output_path,
                encoder=encoder,
                preset=preset,
                preset_flag=preset_flag,
                quality_flag=quality_flag,
                quality=crf,
                crf=crf,
            )
            # Tokenize before substitution so UNC prefixes, spaces and quotes in paths survive.
            command = [arg.format(**values) for arg in shlex.split(custom_template)]
        except KeyError as exc:
            raise RuntimeError(f"自定义 FFmpeg 模板变量不存在: {exc}") from exc
        if not command:
            raise RuntimeError("自定义 FFmpeg 模板为空")
        # The console emits "ffmpeg" even for a configured Windows ffmpeg.exe.
        # Run the executable selected on this host, never a path from a template.
        expected = Path(ffmpeg).name.casefold()
        if command[0].casefold() not in {expected, expected.removesuffix(".exe"), ffmpeg.casefold(), "ffmpeg", "ffmpeg.exe"}:
            raise RuntimeError("自定义 FFmpeg 模板只能调用配置的 ffmpeg 可执行文件")
        command[0] = ffmpeg
        return command
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        *_nvdec_options(input_path, encoder),
        "-i",
        input_path,
        "-map",
        "0",
        "-c:v",
        encoder,
        preset_flag,
        preset,
        quality_flag,
        crf,
        "-c:a",
        "copy",
        "-c:s",
        "copy",
        output_path,
        "-y",
    ]
    extra = os.getenv("TRANSCODE_FFMPEG_EXTRA", "").strip()
    if extra:
        command = command[:-2] + extra.split() + [output_path, "-y"]
    return command


def find_ffprobe(ffmpeg_bin: str) -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    executable = Path(shutil.which(ffmpeg_bin) or ffmpeg_bin)
    sibling = executable.parent / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
    return str(sibling) if sibling.is_file() else None


def run_ffprobe(path: Path) -> dict[str, Any]:
    ffprobe = find_ffprobe(os.getenv("FFMPEG_BIN", "ffmpeg"))
    if not ffprobe:
        raise RuntimeError("未找到 ffprobe，不能校验成品")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
        creationflags=WINDOWS_CREATE_NO_WINDOW,
    )
    return json.loads(result.stdout or "{}")


def probe_video_end(path: Path, stream_index: int, expected_end: float) -> float:
    """Read real packet timestamps near EOF. A partial Matroska file can retain its original duration."""
    ffprobe = find_ffprobe(os.getenv("FFMPEG_BIN", "ffmpeg"))
    if not ffprobe:
        raise RuntimeError("未找到 ffprobe，无法验证视频片尾")
    # Seek before EOF and limit the read even for an input with a broken seek index.
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", str(stream_index),
         "-read_intervals", f"{max(0, expected_end - 8):.6f}%+120",
         "-show_entries", "packet=pts_time,duration_time", "-of", "json", str(path)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=40,
        creationflags=WINDOWS_CREATE_NO_WINDOW,
    )
    if result.returncode or result.stderr.strip():
        raise RuntimeError("片尾数据读取异常，文件可能不完整")
    end = None
    for packet in json.loads(result.stdout).get("packets", []):
        try:
            timestamp = float(packet["pts_time"]) + float(packet.get("duration_time") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(timestamp):
            end = max(timestamp, end) if end is not None else timestamp
    if end is None:
        raise RuntimeError("片尾没有可读视频帧")
    return end


def probe_video_duration(path: str) -> float:
    try:
        probe = run_ffprobe(Path(path))
        return float(probe.get("format", {}).get("duration") or 0)
    except Exception:
        return 0.0
