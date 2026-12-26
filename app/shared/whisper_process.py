"""Run native speech recognition outside the Windows Worker process."""

from __future__ import annotations

import logging
import multiprocessing
import os
from pathlib import Path
from typing import Any, Callable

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


def recognize(model: Any, video: str, language: str | None, progress: Callable[[float, float], None],
              cancelled: Callable[[], bool]) -> tuple[list[SubtitleSegment], float, str | None] | None:
    raw, info = model.transcribe(
        video, language=language, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
        beam_size=5, word_timestamps=True, condition_on_previous_text=False,
        hallucination_silence_threshold=2.0,
    )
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
    return segments, duration, getattr(info, "language", None)


def _child(pipe, model_args, video, language):
    # Only the parent owns the job store, output files and translation credentials.
    with pipe:
        try:
            model = load_model(*model_args)
            result = recognize(model, video, language, lambda *p: pipe.send(("progress", p)), lambda: False)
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
