"""Validate transcoded streams, subtitle content and timing coverage."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .media import file_stat_payload


SUBTITLE_TIMESTAMP_RE = re.compile(
    r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})(?P<f>[,.]\d{1,3})?"
)


def subtitle_timestamp_seconds(value: str) -> float:
    match = SUBTITLE_TIMESTAMP_RE.search(value or "")
    if not match:
        return 0.0
    fraction = str(match.group("f") or "").replace(",", ".")
    return (
        int(match.group("h")) * 3600
        + int(match.group("m")) * 60
        + int(match.group("s"))
        + (float(fraction) if fraction else 0.0)
    )


def subtitle_last_timestamp(raw: str) -> float:
    last = 0.0
    for match in SUBTITLE_TIMESTAMP_RE.finditer(raw or ""):
        last = max(last, subtitle_timestamp_seconds(match.group(0)))
    return last


@dataclass(frozen=True)
class MediaValidation:
    probe_video_duration: Callable[[str], float]
    run_ffprobe: Callable[[Path], dict[str, Any]]

    def validate_video_output(self, path: str, *, target_codec: str = "", source_path: str = "") -> dict[str, Any]:
        output = Path(path)
        if not output.exists() or not output.is_file():
            return {"ok": False, "reason": "输出文件不存在", "path": str(output)}
        first = output.stat().st_size
        time.sleep(0.2)
        second = output.stat().st_size
        if first <= 0 or first != second:
            return {"ok": False, "reason": "输出文件大小不稳定或为空", "path": str(output), "size_before": first, "size_after": second}
        try:
            probe = self.run_ffprobe(output)
        except Exception as exc:
            return {"ok": False, "reason": f"ffprobe 校验失败: {exc}", "path": str(output)}
        video_streams = [item for item in probe.get("streams", []) if item.get("codec_type") == "video"]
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
        if duration <= 0:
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
        payload = file_stat_payload(output)
        if int(payload.get("file_size") or 0) < 4096:
            return {
                "ok": False,
                "reason": "视频文件大小异常",
                "path": str(output),
                "codec_name": codec_name,
                "duration": duration,
                "file_size": payload.get("file_size"),
            }
        source_duration = self.probe_video_duration(source_path) if source_path else 0.0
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

    def validate_subtitle_output(self, path: str, *, video_path: str = "") -> dict[str, Any]:
        subtitle = Path(path)
        if not subtitle.exists() or not subtitle.is_file():
            return {"ok": False, "reason": "字幕文件不存在", "path": str(subtitle)}
        raw = subtitle.read_text(encoding="utf-8", errors="strict")
        if not raw.strip():
            return {"ok": False, "reason": "字幕文件为空", "path": str(subtitle)}
        chinese_chars = sum(1 for char in raw if "\u4e00" <= char <= "\u9fff")
        visible_chars = sum(1 for char in raw if not char.isspace())
        ratio = chinese_chars / visible_chars if visible_chars else 0
        cues = raw.count("-->")
        if cues <= 0:
            return {"ok": False, "reason": "字幕时间轴无效", "path": str(subtitle), "cue_count": cues}
        if ratio < 0.03:
            return {"ok": False, "reason": "中文字幕占比过低", "path": str(subtitle), "chinese_ratio": ratio, "cue_count": cues}
        payload = file_stat_payload(subtitle)
        last_timestamp = subtitle_last_timestamp(raw)
        video_duration = self.probe_video_duration(video_path) if video_path else 0.0
        if video_duration > 0:
            min_coverage = max(1.0, video_duration * 0.5)
            if last_timestamp < min_coverage:
                return {
                    "ok": False,
                    "reason": "字幕覆盖时长过短",
                    "path": str(subtitle),
                    "chinese_ratio": ratio,
                    "cue_count": cues,
                    "last_timestamp": last_timestamp,
                    "video_duration": video_duration,
                    "min_coverage": min_coverage,
                }
        payload.update({
            "ok": True,
            "path": str(subtitle),
            "chinese_ratio": ratio,
            "cue_count": cues,
            "last_timestamp": last_timestamp,
            "video_duration": video_duration,
        })
        return payload
