"""Run native speech recognition outside the Windows Worker process."""

from __future__ import annotations

import logging
import math
import multiprocessing
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from .ffmpeg import run_ffprobe
from .runtime import WINDOWS_CREATE_NO_WINDOW
from .subtitle_service import SubtitleSegment, add_nvidia_dll_dirs, subtitle_word_bounds


def use_child_process() -> bool:
    return os.name == "nt" and os.getenv("COMPUTE_NODE_ONLY", "").strip().lower() in {"1", "yes", "on", "true"}


def load_model(source: str, device: str, compute_type: str, directory: Path | None) -> Any:
    if device == "cuda":
        add_nvidia_dll_dirs()
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("缺少 faster-whisper，请先安装 requirements.txt 里的依赖") from exc
    if directory:
        directory.mkdir(parents=True, exist_ok=True)
    return WhisperModel(source, device=device, compute_type=compute_type, download_root=str(directory) if directory else None)


def _audio_duration(probe: dict[str, Any]) -> float:
    track = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not track:
        raise RuntimeError("视频缺少可识别的音轨")
    container = probe.get("format", {})

    def seconds(value: Any) -> float:
        try:
            number = float(value)
        except (ValueError, TypeError):
            return 0.0
        return number if math.isfinite(number) else 0.0

    duration = seconds(track.get("duration"))
    if duration > 0:
        # FFmpeg rebases timestamps to the input start. Account for a delayed first sample.
        start = seconds(track.get("start_time", container.get("start_time")))
        return duration + start - seconds(container.get("start_time"))
    return seconds(container.get("duration"))


def decode_audio(video: str):
    """Decode the entire first audio track with FFmpeg before running the Windows model.

    PyAV can return a truncated buffer without reporting an error on some AV1 files.
    A pipe also ensures that terminating the recognition process closes the decoder's
    output, without leaving a full-length copy of the audio on disk.
    """
    import numpy as np

    expected = _audio_duration(run_ffprobe(Path(video)))
    args = [
        os.getenv("FFMPEG_BIN", "ffmpeg"), "-nostdin", "-hide_banner", "-v", "error",
        "-threads", "1", "-i", video, "-map", "0:a:0", "-ac", "1",
        "-af", "aresample=16000:async=1:first_pts=0", "-ar", "16000", "-f", "s16le", "pipe:1",
    ]
    raw = bytearray()
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=WINDOWS_CREATE_NO_WINDOW) as decoder:
        while chunk := decoder.stdout.read(1024 * 1024):
            raw.extend(chunk)
        if decoder.wait() or not raw or len(raw) % 2:
            raise RuntimeError("FFmpeg 音频解码失败，未生成字幕")
    duration = len(raw) / 32000
    if expected > 0 and abs(duration - expected) > max(2.0, expected * 0.005):
        raise RuntimeError(f"解码音轨时长不匹配，预期 {expected:.2f} 秒，实际 {duration:.2f} 秒，未生成字幕")
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    samples /= 32768.0
    return samples


def _recover_late_speech(model: Any, audio: Any, language: str, params: dict[str, Any], duration: float,
                         segments: list[SubtitleSegment], cancelled: Callable[[], bool]) -> None:
    """A conservative second VAD pass for long tracks that would fail the coverage check."""
    later, _ = model.transcribe(
        audio, language=language, **{**params, "vad_parameters": {
            "min_silence_duration_ms": 500, "speech_pad_ms": 300, "threshold": 0.32,
        }},
    )
    for item in later:
        if cancelled():
            return
        # Keep the original transcript intact. A relaxed detector can mistake noise for speech
        # and join words from unrelated parts of a long silence into one segment.
        if (item.avg_logprob < -0.8 or item.no_speech_prob > 0.35 or item.compression_ratio > 2.2
                or not item.words):
            continue
        bounds = subtitle_word_bounds(item)
        if not bounds:
            continue
        start, end = bounds
        if (not segments[-1].end + 0.1 <= start < end <= duration or end - start > 8
                or any(b.start - a.end > 1.5 for a, b in zip(item.words, item.words[1:]))):
            continue
        text = " ".join(str(item.text).split())
        if text:
            segments.append(SubtitleSegment(start=start, end=end, text=text, timing_from_words=True))


def recognize(model: Any, video: Any, language: str | None, progress: Callable[[float, float], None],
              cancelled: Callable[[], bool]) -> tuple[list[SubtitleSegment], float, str | None] | None:
    params = dict(
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
        beam_size=5, word_timestamps=True, condition_on_previous_text=False,
        hallucination_silence_threshold=2.0,
    )
    raw, info = model.transcribe(video, language=language, **params)
    duration = float(getattr(info, "duration", 0.0) or 0.0)
    segments = []
    for segment in raw:
        if cancelled():
            return None
        text = " ".join(str(segment.text).split())
        if text:
            bounds = subtitle_word_bounds(segment)
            start, end = bounds or (float(segment.start), float(segment.end))
            segments.append(SubtitleSegment(start=start, end=end, text=text, timing_from_words=bounds is not None))
        if duration:
            progress(max(0.0, min(duration, float(segment.end))), duration)
    detected = getattr(info, "language", None)
    if (not isinstance(video, str) and duration >= 120 and segments and segments[-1].end < duration * 0.5
            and detected and float(getattr(info, "language_probability", 0.0) or 0.0) >= 0.85):
        if cancelled():
            return None
        _recover_late_speech(model, video, detected, params, duration, segments, cancelled)
        if cancelled():
            return None
    return segments, duration, detected


def _child(pipe, model_args, video, language):
    # Only the parent owns the job store, output files and translation credentials.
    with pipe:
        try:
            model = load_model(*model_args)
            result = recognize(model, decode_audio(video), language, lambda *p: pipe.send(("progress", p)), lambda: False)
            pipe.send(("result", result))
        except Exception as exc:
            pipe.send(("error", str(exc)))


class RecognitionInterrupted(RuntimeError):
    pass


def _run_once(model_args, video, language, progress, cancelled):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_child, args=(writer, model_args, video, language), daemon=True)
    with reader, writer:
        process.start()
        writer.close()
        try:
            while not cancelled():
                try:
                    if not reader.poll(0.5):
                        if process.is_alive():
                            continue
                        break
                    kind, value = reader.recv()
                except (EOFError, OSError):
                    break
                if kind == "progress":
                    progress(*value)
                elif kind == "error":
                    raise RuntimeError(value)
                elif kind == "result":
                    process.join(timeout=3)
                    return value
                else:
                    raise RuntimeError("无法识别语音识别子进程返回的数据")
            if cancelled():
                return None
            process.join(timeout=3)
            raise RecognitionInterrupted(f"语音识别进程异常退出，退出码 {process.exitcode}")
        finally:
            if process.is_alive():
                process.terminate()
            process.join()
            process.close()


def recognize_in_child(model_args, video, language, progress, cancelled):
    try:
        return _run_once(model_args, video, language, progress, cancelled)
    except RecognitionInterrupted as exc:
        if cancelled():
            return None
        # No partial transcript has been published. Retry one fresh native process.
        logging.getLogger(__name__).warning("%s，重新识别一次", exc)
        return _run_once(model_args, video, language, progress, cancelled)
