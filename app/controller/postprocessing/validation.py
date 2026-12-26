"""Validate transcoded streams, subtitle content and timing coverage."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ...shared.transcode_output import check_video_streams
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
        return check_video_streams(
            output, probe, target_codec, lambda: self.probe_video_duration(source_path) if source_path else 0.0,
        )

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
