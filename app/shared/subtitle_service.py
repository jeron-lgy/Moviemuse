from __future__ import annotations

import gc
import json
import logging
import math
import os
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .path_policy import configured_compute_roots, require_path_within

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".mov", ".avi", ".m4v", ".ts", ".webm"}
COMPUTE_SETTINGS_FILE = "compute_settings.json"
SUBTITLE_END_PADDING_SECONDS = 0.2
SUBTITLE_MIN_DURATION_SECONDS = 0.6
SUBTITLE_MAX_DURATION_SECONDS = 12.0
SUBTITLE_INTER_CUE_GAP_SECONDS = 0.08
MANAGED_WHISPER_MODEL_FILES = ("config.json", "model.bin", "tokenizer.json")


def managed_whisper_model_source(model_name: str, model_dir: Path | None) -> str:
    """Prefer a Worker-managed flat model directory when it is complete."""
    if not model_dir:
        return model_name
    candidate = model_dir / Path(str(model_name)).name
    if candidate.is_dir() and all((candidate / name).is_file() for name in MANAGED_WHISPER_MODEL_FILES):
        return str(candidate)
    return model_name


@dataclass
class SubtitleSettings:
    data_dir: Path
    default_model: str = "large-v3"
    model_dir: Path | None = None
    device: str = "cuda"
    compute_type: str = "float16"
    default_output_dir: Path | None = None
    api_token: str = ""
    path_map: list[tuple[str, str]] = field(default_factory=list)
    allowed_media_dirs: list[Path] = field(default_factory=list)
    max_workers: int = 1
    translation_max_workers: int = 1
    default_translate_backend: str = "google"
    google_translate_url: str = "https://translate.google.com/translate_a/single"
    deepl_api_url: str = "https://api-free.deepl.com/v2/translate"
    deepl_api_key: str = ""
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_batch_size: int = 12
    openai_max_concurrency: int = 2
    # These legacy storage keys are shared LLM behavior settings for both
    # OpenAI-compatible APIs (including DeepSeek) and local Ollama.
    openai_translation_style: str = "adult_natural"
    openai_style_intensity: str = "medium"
    openai_context_lines: int = 2
    openai_glossary: str = ""
    ollama_url: str = ""
    ollama_model: str = "qwen2.5:7b"


def translation_backend_config_error(backend: str, settings: SubtitleSettings | dict[str, Any]) -> str:
    """Return a user-facing error when a requested translation backend is incomplete."""
    normalized = str(backend or "google").strip().lower()

    def value(key: str) -> str:
        raw = settings.get(key, "") if isinstance(settings, dict) else getattr(settings, key, "")
        return str(raw or "").strip()

    if normalized in {"", "none", "google", "auto"}:
        return ""
    if normalized == "deepl":
        missing = []
        if not value("deepl_api_url"):
            missing.append("API URL")
        if not value("deepl_api_key"):
            missing.append("API Key")
        return f"DeepL 翻译配置不完整：请填写{'、'.join(missing)}。" if missing else ""
    if normalized in {"deepseek", "openai"}:
        missing = []
        if not value("openai_base_url"):
            missing.append("API Base URL")
        if not value("openai_api_key"):
            missing.append("API Key")
        if not value("openai_model"):
            missing.append("模型名")
        label = "DeepSeek" if normalized == "deepseek" else "OpenAI 兼容"
        return f"{label}翻译配置不完整：请填写{'、'.join(missing)}。" if missing else ""
    if normalized == "ollama":
        missing = []
        if not value("ollama_url"):
            missing.append("Ollama URL")
        if not value("ollama_model"):
            missing.append("模型名")
        return f"Ollama 翻译配置不完整：请填写{'、'.join(missing)}。" if missing else ""
    return f"不支持的翻译后端: {normalized}"


def ensure_translation_backend_configured(backend: str, settings: SubtitleSettings | dict[str, Any]) -> None:
    error = translation_backend_config_error(backend, settings)
    if error:
        raise ValueError(error)


@dataclass
class SubtitleSegment:
    start: float
    end: float
    text: str
    translated_text: str = ""
    timing_from_words: bool = False


@dataclass
class SubtitleJob:
    id: str
    video_path: str
    output_dir: str
    source_language: str | None
    target_language: str
    model: str
    translate: bool
    translate_backend: str = "google"
    status: str = "queued"
    progress: float = 0.0
    message: str = "等待处理"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    original_srt: str | None = None
    translated_srt: str | None = None
    bilingual_srt: str | None = None
    original_vtt: str | None = None
    translated_vtt: str | None = None
    detected_language: str | None = None
    duration: float | None = None
    error: str | None = None


def compute_settings_path(data_dir: Path) -> Path:
    return data_dir / COMPUTE_SETTINGS_FILE


def load_compute_config(data_dir: Path) -> dict[str, Any]:
    path = compute_settings_path(data_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_compute_config(data_dir: Path, payload: dict[str, Any]) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = compute_settings_path(data_dir)
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if value in (None, ""):
            continue
        if isinstance(value, str):
            value = value.strip()
        if key in {"deepl_api_key", "openai_api_key", "subtitle_api_token"}:
            value = clean_api_secret(value)
        elif key == "openai_base_url":
            value = normalize_openai_base_url(value)
        elif key == "ollama_url":
            value = str(value or "").strip().rstrip("/")
        cleaned[key] = value
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def config_value(config: dict[str, Any], key: str, env_name: str, default: str = "") -> str:
    value = config.get(key)
    if value not in (None, ""):
        return str(value)
    return os.getenv(env_name, default).strip()


def clean_api_secret(value: Any) -> str:
    secret = str(value or "").strip().strip('"').strip("'")
    if secret.lower().startswith("bearer "):
        secret = secret[7:].strip()
    return secret


def normalize_openai_base_url(value: Any) -> str:
    url = str(value or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if url.lower().endswith(suffix):
        url = url[: -len(suffix)].rstrip("/")
    if url.lower() in {"https://api.deepseek.com/anthropic", "https://api.deepseek.com/anthropic/v1"}:
        url = "https://api.deepseek.com"
    return url


def config_int(config: dict[str, Any], key: str, env_name: str, default: int, minimum: int = 1) -> int:
    raw = config.get(key)
    if raw in (None, ""):
        raw = os.getenv(env_name, str(default))
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def load_subtitle_settings(data_dir: Path) -> SubtitleSettings:
    config = load_compute_config(data_dir)
    output_dir = config_value(config, "subtitle_output_dir", "SUBTITLE_OUTPUT_DIR")
    model_dir = config_value(config, "whisper_model_dir", "WHISPER_MODEL_DIR", str(data_dir / "whisper-models"))
    path_map = parse_path_map(config_value(config, "subtitle_path_map", "SUBTITLE_PATH_MAP"))
    return SubtitleSettings(
        data_dir=data_dir,
        default_model=config_value(config, "whisper_model", "WHISPER_MODEL", "large-v3"),
        model_dir=Path(model_dir) if model_dir else None,
        device=config_value(config, "whisper_device", "WHISPER_DEVICE", "cuda"),
        compute_type=config_value(config, "whisper_compute_type", "WHISPER_COMPUTE_TYPE", "float16"),
        default_output_dir=Path(output_dir) if output_dir else None,
        api_token=config_value(config, "subtitle_api_token", "SUBTITLE_API_TOKEN"),
        path_map=path_map,
        allowed_media_dirs=configured_compute_roots(path_map),
        max_workers=config_int(config, "subtitle_max_workers", "SUBTITLE_MAX_WORKERS", 1),
        translation_max_workers=config_int(
            config,
            "translation_max_workers",
            "TRANSLATION_MAX_WORKERS",
            config_int(config, "openai_max_concurrency", "TRANSLATE_OPENAI_MAX_CONCURRENCY", 1),
        ),
        default_translate_backend=config_value(config, "default_translate_backend", "DEFAULT_TRANSLATE_BACKEND", "google"),
        google_translate_url=config_value(
            config,
            "google_translate_url",
            "GOOGLE_TRANSLATE_URL",
            "https://translate.google.com/translate_a/single",
        ),
        deepl_api_url=config_value(config, "deepl_api_url", "DEEPL_API_URL", "https://api-free.deepl.com/v2/translate"),
        deepl_api_key=clean_api_secret(config_value(config, "deepl_api_key", "DEEPL_API_KEY")),
        openai_base_url=normalize_openai_base_url(config_value(config, "openai_base_url", "TRANSLATE_OPENAI_BASE_URL")),
        openai_api_key=clean_api_secret(config_value(config, "openai_api_key", "TRANSLATE_OPENAI_API_KEY")),
        openai_model=config_value(config, "openai_model", "TRANSLATE_OPENAI_MODEL", "gpt-4.1-mini"),
        openai_batch_size=config_int(config, "openai_batch_size", "TRANSLATE_OPENAI_BATCH_SIZE", 12),
        openai_max_concurrency=config_int(
            config,
            "openai_max_concurrency",
            "TRANSLATE_OPENAI_MAX_CONCURRENCY",
            2,
        ),
        openai_translation_style=config_value(
            config,
            "openai_translation_style",
            "TRANSLATE_OPENAI_STYLE",
            "adult_natural",
        ),
        openai_style_intensity=config_value(
            config,
            "openai_style_intensity",
            "TRANSLATE_OPENAI_STYLE_INTENSITY",
            "medium",
        ),
        openai_context_lines=config_int(config, "openai_context_lines", "TRANSLATE_OPENAI_CONTEXT_LINES", 2, minimum=0),
        openai_glossary=config_value(config, "openai_glossary", "TRANSLATE_OPENAI_GLOSSARY"),
        ollama_url=config_value(config, "ollama_url", "OLLAMA_URL").rstrip("/"),
        ollama_model=config_value(config, "ollama_model", "OLLAMA_TRANSLATE_MODEL", "qwen2.5:7b"),
    )


def parse_path_map(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in raw.split(";"):
        if not item.strip() or "=" not in item:
            continue
        source, target = item.split("=", 1)
        pairs.append((source.strip().replace("\\", "/"), target.strip()))
    return pairs


def map_remote_path(path: str, settings: SubtitleSettings) -> Path:
    normalized = path.strip().replace("\\", "/")
    for remote_prefix, local_prefix in settings.path_map:
        if normalized == remote_prefix or normalized.startswith(remote_prefix.rstrip("/") + "/"):
            suffix = normalized[len(remote_prefix.rstrip("/")) :].lstrip("/")
            return Path(local_prefix) / Path(*suffix.split("/"))
    return Path(path)


def add_nvidia_dll_dirs() -> None:
    try:
        import nvidia
    except ImportError:
        return

    nvidia_roots = list(getattr(nvidia, "__path__", []))
    if not nvidia_roots:
        return
    bin_dirs = [
        Path(nvidia_roots[0]) / "cublas" / "bin",
        Path(nvidia_roots[0]) / "cudnn" / "bin",
        Path(nvidia_roots[0]) / "cuda_nvrtc" / "bin",
    ]
    existing_path = os.environ.get("PATH", "")
    additions = [str(path) for path in bin_dirs if path.exists() and str(path) not in existing_path]
    if additions:
        os.environ["PATH"] = ";".join(additions + [existing_path])


def srt_timestamp(seconds: float) -> str:
    milliseconds = int(round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def vtt_timestamp(seconds: float) -> str:
    return srt_timestamp(seconds).replace(",", ".")


def parse_subtitle_timestamp(value: str) -> float:
    raw = value.strip().replace(",", ".")
    hours, minutes, rest = raw.split(":", 2)
    seconds, milliseconds = (rest.split(".", 1) + ["0"])[:2]
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(milliseconds[:3].ljust(3, "0")) / 1000
    )


def normalize_subtitle_language_tag(language: str | None, default: str = "und") -> str:
    raw = str(language or "").strip().replace("_", "-")
    if not raw or raw.lower() == "auto":
        return default
    aliases = {
        "zh": "zh-CN",
        "zh-cn": "zh-CN",
        "chi": "zh-CN",
        "zho": "zh-CN",
        "ja": "ja",
        "jp": "ja",
        "jpn": "ja",
        "japanese": "ja",
        "en": "en",
        "eng": "en",
        "ko": "ko",
        "kor": "ko",
    }
    normalized = aliases.get(raw.lower())
    if normalized:
        return normalized
    if not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", raw):
        return default
    parts = raw.split("-")
    return "-".join(
        part.lower() if index == 0 else (part.upper() if len(part) == 2 and part.isalpha() else part)
        for index, part in enumerate(parts)
    )


def subtitle_output_paths(
    output_dir: Path,
    video_path: Path,
    source_language: str | None,
    target_language: str | None,
) -> dict[str, Path]:
    source_tag = normalize_subtitle_language_tag(source_language)
    target_tag = normalize_subtitle_language_tag(target_language, default="zh-CN")
    source_suffix = source_tag if source_tag != target_tag else f"source.{source_tag}"
    stem = video_path.stem
    return {
        "original_srt": output_dir / f"{stem}.{source_suffix}.srt",
        "original_vtt": output_dir / f"{stem}.{source_suffix}.vtt",
        "translated_srt": output_dir / f"{stem}.{target_tag}.srt",
        "translated_vtt": output_dir / f"{stem}.{target_tag}.vtt",
        "bilingual_srt": output_dir / f"{stem}.bilingual.{target_tag}.srt",
    }


def subtitle_word_bounds(raw_segment: Any) -> tuple[float, float] | None:
    words = list(getattr(raw_segment, "words", None) or [])
    starts: list[float] = []
    ends: list[float] = []
    for word in words:
        try:
            start = float(word.start)
            end = float(word.end)
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(start):
            starts.append(start)
        if math.isfinite(end):
            ends.append(end)
    if not starts or not ends:
        return None
    start = min(starts)
    end = max(ends)
    if end <= start:
        return None
    return start, end


def fallback_subtitle_duration(text: str) -> float:
    visible_characters = len(re.sub(r"\s+", "", str(text or "")))
    return min(8.0, max(2.0, 1.2 + visible_characters / 5.0))


def normalize_subtitle_timing(segments: list[SubtitleSegment]) -> list[SubtitleSegment]:
    normalized: list[SubtitleSegment] = []
    for segment in segments:
        try:
            start = max(0.0, float(segment.start))
            end = float(segment.end)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        if segment.timing_from_words:
            end += SUBTITLE_END_PADDING_SECONDS
            maximum_duration = SUBTITLE_MAX_DURATION_SECONDS
        else:
            maximum_duration = min(SUBTITLE_MAX_DURATION_SECONDS, fallback_subtitle_duration(segment.text))
        end = min(end, start + maximum_duration)
        normalized.append(replace(segment, start=start, end=max(start, end)))

    for index, segment in enumerate(normalized):
        next_start = normalized[index + 1].start if index + 1 < len(normalized) else None
        latest_end = segment.start + SUBTITLE_MAX_DURATION_SECONDS
        if next_start is not None and next_start > segment.start:
            # An 80 ms gap must not consume the entire cue at SRT/VTT precision.
            limit = next_start - SUBTITLE_INTER_CUE_GAP_SECONDS
            if round(limit * 1000) <= round(segment.start * 1000):
                limit = next_start
            latest_end = min(latest_end, limit)
        end = min(latest_end, max(segment.end, segment.start + SUBTITLE_MIN_DURATION_SECONDS))
        normalized[index] = replace(segment, end=end)
    return normalized


def read_srt(path: Path) -> list[SubtitleSegment]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip():
            current.append(line)
            continue
        if current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    segments: list[SubtitleSegment] = []
    for block in blocks:
        items = block[1:] if block and block[0].strip().isdigit() else block
        timing_index = next((index for index, item in enumerate(items) if "-->" in item), -1)
        if timing_index < 0:
            continue
        start_raw, end_raw = [item.strip() for item in items[timing_index].split("-->", 1)]
        text = "\n".join(items[timing_index + 1 :]).strip()
        if not text:
            continue
        try:
            segments.append(
                SubtitleSegment(
                    start=parse_subtitle_timestamp(start_raw),
                    end=parse_subtitle_timestamp(end_raw.split()[0]),
                    text=text,
                )
            )
        except (ValueError, IndexError):
            continue
    return segments


def translation_source_text(
    text: str,
    source_language: str | None = "auto",
    target_language: str = "zh",
) -> tuple[str, bool]:
    """Extract Japanese source lines when a segment looks like Chinese/Japanese bilingual output."""
    source = str(source_language or "auto").lower()
    target = str(target_language or "").lower()
    if not target.startswith("zh") or source not in {"auto", "ja", "jp", "jpn", "japanese"}:
        return text, False
    lines = [line for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return text, False
    kana_indexes = [index for index, line in enumerate(lines) if re.search(r"[\u3040-\u30ff]", line)]
    target_indexes = [
        index
        for index, line in enumerate(lines)
        if index not in kana_indexes and re.search(r"[\u4e00-\u9fff]", line)
    ]
    if not kana_indexes or not target_indexes:
        return text, False

    first_source = min(kana_indexes)
    last_source = max(kana_indexes)
    if any(index < first_source for index in target_indexes):
        extracted = "\n".join(lines[first_source:]).strip()
    elif any(index > last_source for index in target_indexes):
        extracted = "\n".join(lines[: last_source + 1]).strip()
    else:
        extracted = "\n".join(lines[index] for index in kana_indexes).strip()
    return (extracted or text), bool(extracted and extracted != str(text).strip())


def translation_source_segments(
    segments: list[SubtitleSegment],
    source_language: str | None = "auto",
    target_language: str = "zh",
) -> tuple[list[SubtitleSegment], int]:
    prepared: list[SubtitleSegment] = []
    extracted_count = 0
    for segment in segments:
        text, extracted = translation_source_text(segment.text, source_language, target_language)
        prepared.append(replace(segment, text=text))
        extracted_count += int(extracted)
    return prepared, extracted_count


def _atomic_write_text(path: Path, text: str) -> None:
    # Keep the previous complete file visible until the replacement is flushed.
    temporary = path.with_name(f".moviemuse-{uuid.uuid4().hex}.part")
    with temporary.open("x", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    # A concurrent Windows reader can temporarily deny FILE_SHARE_DELETE.
    # Retry just the rename, never truncate the last complete manifest or subtitle.
    for delay in (0, .02, .05, .1, .2, .4, .8):
        if delay:
            time.sleep(delay)
        try:
            os.replace(temporary, path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or delay == .8:
                raise


def _require_subtitle_content(segments: list[SubtitleSegment], translated: bool) -> None:
    if not any((segment.translated_text if translated else segment.text).strip() for segment in segments):
        raise ValueError("没有有效字幕内容，保留已有字幕")


def write_srt(path: Path, segments: list[SubtitleSegment], translated: bool = False, bilingual: bool = False) -> None:
    _require_subtitle_content(segments, translated or bilingual)
    lines: list[str] = []
    for index, segment in enumerate(segments, start=1):
        text = segment.translated_text if translated else segment.text
        if bilingual:
            text = "\n".join(part for part in [segment.translated_text, segment.text] if part)
        lines.extend(
            [
                str(index),
                f"{srt_timestamp(segment.start)} --> {srt_timestamp(segment.end)}",
                text.strip(),
                "",
            ]
        )
    _atomic_write_text(path, "\n".join(lines))


def write_vtt(path: Path, segments: list[SubtitleSegment], translated: bool = False) -> None:
    _require_subtitle_content(segments, translated)
    lines = ["WEBVTT", ""]
    for segment in segments:
        text = segment.translated_text if translated else segment.text
        lines.extend(
            [
                f"{vtt_timestamp(segment.start)} --> {vtt_timestamp(segment.end)}",
                text.strip(),
                "",
            ]
        )
    _atomic_write_text(path, "\n".join(lines))


class SubtitleService:
    def __init__(self, settings: SubtitleSettings):
        self.settings = settings
        self.jobs_path = settings.data_dir / "subtitle_jobs.json"
        self.upload_dir = settings.data_dir / "subtitle_uploads"
        self.lock = threading.Lock()
        self.queue: queue.Queue[str | None] = queue.Queue()
        self.translation_queue: queue.Queue[str | None] = queue.Queue()
        self.jobs: dict[str, SubtitleJob] = {}
        self.cancelled_jobs: set[str] = set()
        self._model_cache: dict[tuple[str, str, str, str], Any] = {}
        self._model_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._closed = False
        self._workers: list[threading.Thread] = []
        self._translation_workers: list[threading.Thread] = []
        self._status_worker: threading.Thread | None = None
        self._load_jobs()
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        for index in range(settings.max_workers):
            worker = threading.Thread(target=self._worker_loop, name=f"subtitle-worker-{index + 1}", daemon=True)
            worker.start()
            self._workers.append(worker)
        for index in range(max(1, min(4, int(settings.translation_max_workers or 1)))):
            translation_worker = threading.Thread(
                target=self._translation_worker_loop,
                name=f"subtitle-translation-worker-{index + 1}",
                daemon=True,
            )
            translation_worker.start()
            self._translation_workers.append(translation_worker)
        if os.getenv("COMPUTE_NODE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}:
            self._status_worker = threading.Thread(target=self._status_loop, name="subtitle-status", daemon=True)
            self._status_worker.start()

    def create_job(
        self,
        video_path: str,
        output_dir: str | None = None,
        source_language: str | None = None,
        target_language: str = "zh",
        model: str | None = None,
        translate: bool = True,
        translate_backend: str = "google",
    ) -> SubtitleJob:
        self._ensure_open()
        job = self._prepare_job(video_path, output_dir, source_language, target_language, model, translate, translate_backend)
        with self.lock:
            self.jobs[job.id] = job
            self._save_jobs_locked()
        self.queue.put(job.id)
        return job

    def create_jobs(self, payloads: list[dict[str, Any]]) -> list[SubtitleJob]:
        self._ensure_open()
        jobs = [
            self._prepare_job(
                str(payload.get("video_path") or ""),
                payload.get("output_dir"),
                payload.get("source_language"),
                str(payload.get("target_language") or "zh"),
                payload.get("model"),
                bool(payload.get("translate", True)),
                str(payload.get("translate_backend") or "google"),
            )
            for payload in payloads
        ]
        with self.lock:
            for job in jobs:
                self.jobs[job.id] = job
            self._save_jobs_locked()
        for job in jobs:
            self.queue.put(job.id)
        return jobs

    def _prepare_job(
        self,
        video_path: str,
        output_dir: str | None = None,
        source_language: str | None = None,
        target_language: str = "zh",
        model: str | None = None,
        translate: bool = True,
        translate_backend: str = "google",
    ) -> SubtitleJob:
        if translate and str(translate_backend or "google").lower() != "none":
            ensure_translation_backend_configured(translate_backend, self.settings)
        resolved_video = map_remote_path(video_path, self.settings).resolve()
        require_path_within(resolved_video, [*self.settings.allowed_media_dirs, self.upload_dir], "视频路径")
        if not resolved_video.exists() or not resolved_video.is_file():
            raise FileNotFoundError(f"视频文件不存在: {resolved_video}")
        if resolved_video.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError(f"不支持的视频格式: {resolved_video.suffix}")
        if resolved_video.stat().st_size < 1024:
            raise ValueError(f"视频文件太小，可能是占位文件或损坏文件: {resolved_video}")

        if output_dir:
            resolved_output = map_remote_path(output_dir, self.settings).resolve()
        elif self.settings.default_output_dir:
            resolved_output = self.settings.default_output_dir.resolve()
        else:
            resolved_output = resolved_video.parent

        require_path_within(resolved_output, [*self.settings.allowed_media_dirs, self.upload_dir], "字幕输出目录")
        resolved_output.mkdir(parents=True, exist_ok=True)
        job = SubtitleJob(
            id=uuid.uuid4().hex,
            video_path=str(resolved_video),
            output_dir=str(resolved_output),
            source_language=source_language or None,
            target_language=target_language or "zh",
            model=model or self.settings.default_model,
            translate=translate,
            translate_backend=translate_backend or "google",
        )
        return job

    def save_upload(self, filename: str, content: bytes) -> Path:
        suffix = Path(filename).suffix.lower()
        if suffix not in VIDEO_EXTENSIONS:
            raise ValueError(f"不支持的视频格式: {suffix}")
        safe_name = f"{uuid.uuid4().hex}{suffix}"
        target = self.upload_dir / safe_name
        target.write_bytes(content)
        return target

    def save_upload_stream(self, filename: str, stream: Any, max_bytes: int) -> Path:
        suffix = Path(filename).suffix.lower()
        if suffix not in VIDEO_EXTENSIONS:
            raise ValueError(f"不支持的视频格式: {suffix}")
        target = self.upload_dir / f"{uuid.uuid4().hex}{suffix}"
        written = 0
        try:
            with target.open("wb") as output:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError(f"上传文件超过 {max_bytes // (1024 ** 3)} GiB 限制")
                    output.write(chunk)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return target

    def get_job(self, job_id: str) -> SubtitleJob | None:
        with self.lock:
            return self.jobs.get(job_id)

    def list_jobs(self, limit: int | None = None) -> list[SubtitleJob]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda job: job.created_at, reverse=True)
            return jobs[:limit] if limit else jobs

    def delete_job(self, job_id: str) -> SubtitleJob:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                raise FileNotFoundError("任务不存在")
            if job.status in {"queued", "running", "translating"}:
                self.cancelled_jobs.add(job_id)
            removed = self.jobs.pop(job_id)
            self._save_jobs_locked()
            return removed

    def cancel_job(self, job_id: str, message: str = "用户手动取消") -> SubtitleJob:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                raise FileNotFoundError("任务不存在")
            if job.status == "completed":
                raise ValueError("已完成任务不能取消")
            self.cancelled_jobs.add(job_id)
            job.status = "cancelled"
            job.progress = 1.0
            job.message = message
            job.error = message
            job.finished_at = time.time()
            job.updated_at = time.time()
            self._save_jobs_locked()
            return replace(job)

    def retry_job(
        self, job_id: str, translate_backend: str | None = None, *, subtitle_repair_only: bool = False,
    ) -> SubtitleJob:
        source = self.get_job(job_id)
        if not source:
            raise FileNotFoundError("任务不存在")
        if source.status not in {"failed", "completed"}:
            raise ValueError("只有失败或已完成的任务可以重新提交")
        retry_backend = translate_backend or self.settings.default_translate_backend or source.translate_backend or "google"
        if source.translate:
            ensure_translation_backend_configured(retry_backend, self.settings)
            original_srt = self._existing_original_srt(source)
            if original_srt:
                return self._create_translation_retry(source, original_srt, retry_backend, isolated=subtitle_repair_only)
        if subtitle_repair_only:
            raise ValueError("没有可复用的原文字幕，未重新执行视频识别")
        return self.create_job(
            video_path=source.video_path,
            output_dir=source.output_dir,
            source_language=source.source_language,
            target_language=source.target_language,
            model=source.model,
            translate=source.translate,
            translate_backend=retry_backend,
        )

    def retry_failed_jobs(self, translate_backend: str | None = None) -> list[SubtitleJob]:
        with self.lock:
            failed_ids = [job.id for job in self.jobs.values() if job.status == "failed"]
            needs_translation = any(self.jobs[job_id].translate for job_id in failed_ids)
        if needs_translation:
            retry_backend = translate_backend or self.settings.default_translate_backend or "google"
            ensure_translation_backend_configured(retry_backend, self.settings)
        retried: list[SubtitleJob] = []
        for job_id in failed_ids:
            try:
                retried.append(self.retry_job(job_id, translate_backend=translate_backend))
            except Exception:
                continue
        return retried

    def _existing_original_srt(self, job: SubtitleJob) -> Path | None:
        candidates: list[Path] = []
        if job.original_srt:
            candidates.append(Path(job.original_srt))
        output_paths = subtitle_output_paths(
            Path(job.output_dir),
            Path(job.video_path),
            job.detected_language or job.source_language,
            job.target_language,
        )
        candidates.append(output_paths["original_srt"])
        candidates.append(Path(job.output_dir) / f"{Path(job.video_path).stem}.srt")
        for path in candidates:
            if path.exists() and path.is_file():
                return path
        return None

    def _existing_original_vtt(self, job: SubtitleJob) -> Path | None:
        candidates: list[Path] = []
        if job.original_vtt:
            candidates.append(Path(job.original_vtt))
        output_paths = subtitle_output_paths(
            Path(job.output_dir),
            Path(job.video_path),
            job.detected_language or job.source_language,
            job.target_language,
        )
        candidates.append(output_paths["original_vtt"])
        candidates.append(Path(job.output_dir) / f"{Path(job.video_path).stem}.vtt")
        for path in candidates:
            if path.exists() and path.is_file():
                return path
        return None

    def _create_translation_retry(
        self, source: SubtitleJob, original_srt: Path, translate_backend: str, *, isolated: bool = False,
    ) -> SubtitleJob:
        self._ensure_open()
        original_vtt = self._existing_original_vtt(source)
        job_id = uuid.uuid4().hex
        output_dir = Path(source.output_dir)
        if isolated:
            # Only the controller may publish a repair beside the active video.
            output_dir = (output_dir / ".moviemuse-repairs" / job_id).resolve()
            require_path_within(output_dir, [*self.settings.allowed_media_dirs, self.upload_dir], "字幕补做目录")
            output_dir.mkdir(parents=True)
        job = SubtitleJob(
            id=job_id,
            video_path=source.video_path,
            output_dir=str(output_dir),
            source_language=source.source_language,
            target_language=source.target_language,
            model=source.model,
            translate=True,
            translate_backend=translate_backend or "google",
            status="queued",
            progress=0.82,
            message="等待翻译字幕",
            started_at=time.time(),
            original_srt=str(original_srt),
            original_vtt=str(original_vtt) if original_vtt else source.original_vtt,
            detected_language=source.detected_language,
            duration=source.duration,
        )
        with self.lock:
            self.jobs[job.id] = job
            self._save_jobs_locked()
        self.translation_queue.put(job.id)
        return job

    def file_for(self, job_id: str, kind: str) -> Path:
        job = self.get_job(job_id)
        if not job:
            raise FileNotFoundError("任务不存在")
        value = getattr(job, kind, None)
        if not value:
            raise FileNotFoundError("文件尚未生成")
        path = Path(value)
        if not path.exists():
            raise FileNotFoundError("文件不存在")
        return path

    def _worker_loop(self) -> None:
        while True:
            job_id = self.queue.get()
            try:
                if job_id is None:
                    return
                self._run_job(job_id)
            finally:
                self.queue.task_done()

    def _translation_worker_loop(self) -> None:
        while True:
            job_id = self.translation_queue.get()
            try:
                if job_id is None:
                    return
                self._run_translation_job(job_id)
            finally:
                self.translation_queue.task_done()

    def _status_loop(self) -> None:
        while not self._stop_event.wait(30):
            with self.lock:
                jobs = list(self.jobs.values())
            active = sum(1 for job in jobs if job.status in {"queued", "running", "translating"})
            print(
                f"[MovieMuse] status active={active} total={len(jobs)} "
                f"model={self.settings.default_model} device={self.settings.device}/{self.settings.compute_type}",
                flush=True,
            )

    def _recognition_heartbeat(self, job_id: str, stop_event: threading.Event, started_at: float) -> None:
        while not stop_event.wait(10):
            current = self.get_job(job_id)
            if not current or current.status != "running" or self._is_cancelled(job_id):
                return
            elapsed = max(0, int(time.monotonic() - started_at))
            minutes, seconds = divmod(elapsed, 60)
            self._update(job_id, message=f"正在识别语音 · 已运行 {minutes:02d}:{seconds:02d}")

    def _run_job(self, job_id: str) -> None:
        job = self.get_job(job_id)
        if not job or self._is_cancelled(job_id):
            return
        print(f"[MovieMuse] job started id={job.id} file={job.video_path}", flush=True)
        self._update(job_id, status="running", progress=0.02, message="加载 Whisper 模型", started_at=time.time())
        try:
            if self._is_cancelled(job_id):
                return
            video_path = Path(job.video_path)
            output_dir = Path(job.output_dir)
            model = self._get_model(job.model)

            if self._is_cancelled(job_id):
                return
            self._update(job_id, progress=0.08, message="正在识别语音")
            recognition_started = time.monotonic()
            recognition_stop = threading.Event()
            recognition_heartbeat = threading.Thread(
                target=self._recognition_heartbeat,
                args=(job_id, recognition_stop, recognition_started),
                name=f"subtitle-recognition-heartbeat-{job_id[:8]}",
                daemon=True,
            )
            recognition_heartbeat.start()
            try:
                segments_iter, info = model.transcribe(
                    str(video_path),
                    language=job.source_language,
                    vad_filter=True,
                    vad_parameters={
                        "min_silence_duration_ms": 500,
                        "speech_pad_ms": 200,
                    },
                    beam_size=5,
                    word_timestamps=True,
                    condition_on_previous_text=False,
                    hallucination_silence_threshold=2.0,
                )
                segments: list[SubtitleSegment] = []
                duration = float(getattr(info, "duration", 0.0) or 0.0)
                detected_language = getattr(info, "language", None)
                for raw_segment in segments_iter:
                    if self._is_cancelled(job_id):
                        return
                    text = " ".join(str(raw_segment.text).split())
                    if text:
                        word_bounds = subtitle_word_bounds(raw_segment)
                        start, end = word_bounds or (float(raw_segment.start), float(raw_segment.end))
                        segments.append(
                            SubtitleSegment(
                                start=start,
                                end=end,
                                text=text,
                                timing_from_words=word_bounds is not None,
                            )
                        )
                    if duration:
                        processed = max(0.0, min(duration, float(raw_segment.end)))
                        self._update(
                            job_id,
                            progress=min(0.78, 0.10 + (processed / duration) * 0.68),
                            message=f"正在识别语音 · 已处理 {srt_timestamp(processed).split(',')[0]} / {srt_timestamp(duration).split(',')[0]}",
                        )
            finally:
                recognition_stop.set()

            if self._is_cancelled(job_id):
                return
            segments = normalize_subtitle_timing(segments)
            output_paths = subtitle_output_paths(
                output_dir,
                video_path,
                detected_language or job.source_language,
                job.target_language,
            )
            original_srt = output_paths["original_srt"]
            original_vtt = output_paths["original_vtt"]
            write_srt(original_srt, segments)
            write_vtt(original_vtt, segments)
            self._update(
                job_id,
                progress=0.82,
                message="原文字幕已生成",
                original_srt=str(original_srt),
                original_vtt=str(original_vtt),
                detected_language=detected_language,
                duration=duration or None,
            )

            if job.translate:
                if self._is_cancelled(job_id):
                    return
                self._update(job_id, status="translating", progress=0.84, message=f"等待翻译字幕 ({job.translate_backend})")
                self.translation_queue.put(job_id)
                print(f"[MovieMuse] transcription completed id={job.id} output={original_srt}", flush=True)
                return

            if self._is_cancelled(job_id):
                return
            self._update(
                job_id,
                status="completed",
                progress=1.0,
                message="字幕任务完成",
                finished_at=time.time(),
            )
            print(f"[MovieMuse] job completed id={job.id} output={original_srt}", flush=True)
        except Exception as exc:
            self._fail_job(job_id, job, exc)
            message = self.get_job(job_id).error if self.get_job(job_id) else str(exc)
            print(f"[MovieMuse] job failed id={job.id} error={message}", flush=True)

    def _run_translation_job(self, job_id: str) -> None:
        job = self.get_job(job_id)
        if not job or self._is_cancelled(job_id):
            return
        try:
            original_srt = self._existing_original_srt(job)
            if not original_srt:
                raise FileNotFoundError("原文 SRT 不存在，无法只重跑翻译")
            segments = read_srt(original_srt)
            if not segments:
                raise RuntimeError(f"原文 SRT 没有可翻译内容: {original_srt}")
            segments, extracted_count = translation_source_segments(
                segments,
                job.detected_language or job.source_language or "auto",
                job.target_language,
            )

            video_path = Path(job.video_path)
            output_dir = Path(job.output_dir)
            if self._is_cancelled(job_id):
                return
            self._update(
                job_id,
                status="translating",
                progress=0.86,
                message=(
                    f"正在翻译字幕 ({job.translate_backend})"
                    + (f"，已从 {extracted_count} 段双语字幕提取原文" if extracted_count else "")
                ),
                original_srt=str(original_srt),
                original_vtt=str(self._existing_original_vtt(job)) if self._existing_original_vtt(job) else job.original_vtt,
            )
            last_reported = {"completed": -1}

            def report_translation_progress(completed: int, total: int) -> None:
                total = max(1, int(total))
                completed = max(0, min(total, int(completed)))
                report_step = max(1, total // 50)
                if completed < total and completed - last_reported["completed"] < report_step:
                    return
                last_reported["completed"] = completed
                self._update(
                    job_id,
                    progress=min(0.98, 0.86 + (completed / total) * 0.12),
                    message=f"正在翻译字幕 ({job.translate_backend}) · {completed}/{total} 段",
                )

            self._translate_segments(
                segments,
                job.detected_language or job.source_language or "auto",
                job.target_language,
                job.translate_backend,
                progress_callback=report_translation_progress,
            )
            if self._is_cancelled(job_id):
                return
            output_paths = subtitle_output_paths(
                output_dir,
                video_path,
                job.detected_language or job.source_language,
                job.target_language,
            )
            translated_srt = output_paths["translated_srt"]
            translated_vtt = output_paths["translated_vtt"]
            bilingual_srt = output_paths["bilingual_srt"]
            write_srt(translated_srt, segments, translated=True)
            write_vtt(translated_vtt, segments, translated=True)
            write_srt(bilingual_srt, segments, bilingual=True)
            self._update(
                job_id,
                status="completed",
                progress=1.0,
                message="字幕任务完成",
                finished_at=time.time(),
                translated_srt=str(translated_srt),
                translated_vtt=str(translated_vtt),
                bilingual_srt=str(bilingual_srt),
                error=None,
            )
            print(f"[MovieMuse] translation completed id={job.id} output={translated_srt}", flush=True)
        except Exception as exc:
            self._fail_job(job_id, job, exc, message="翻译失败")
            current = self.get_job(job_id)
            print(f"[MovieMuse] translation failed id={job.id} error={current.error if current else exc}", flush=True)

    def _fail_job(self, job_id: str, job: SubtitleJob, exc: Exception, message: str = "任务失败") -> None:
        if self._is_cancelled(job_id):
            return
        error = str(exc)
        if "Invalid data found when processing input" in error:
            error = f"视频无法解码，可能不是有效媒体文件或文件已损坏: {job.video_path}"
        current = self.get_job(job_id)
        failure_progress = max(0.0, min(0.99, float((current or job).progress or 0)))
        self._update(
            job_id,
            status="failed",
            progress=failure_progress,
            message=message,
            error=error,
            finished_at=time.time(),
        )

    def _get_model(self, model_name: str) -> Any:
        model_dir = self.settings.model_dir
        model_source = managed_whisper_model_source(model_name, model_dir)
        cache_key = (model_source, self.settings.device, self.settings.compute_type, str(model_dir or ""))
        with self._model_lock:
            cached = self._model_cache.get(cache_key)
            if cached is not None:
                return cached
            if self.settings.device == "cuda":
                add_nvidia_dll_dirs()
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise RuntimeError("缺少 faster-whisper，请先安装 requirements.txt 里的依赖") from exc
            if model_dir:
                model_dir.mkdir(parents=True, exist_ok=True)
            loaded = WhisperModel(
                model_source,
                device=self.settings.device,
                compute_type=self.settings.compute_type,
                download_root=str(model_dir) if model_dir else None,
            )
            # Keep only the currently selected model. Running jobs retain their
            # own local reference until they finish, so this does not interrupt
            # active transcription.
            self._model_cache.clear()
            self._model_cache[cache_key] = loaded
            return loaded

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("字幕服务正在关闭，请稍后重试")

    def close(self, timeout: float = 5.0) -> bool:
        if self._closed:
            threads = [*self._workers, *self._translation_workers]
            if self._status_worker:
                threads.append(self._status_worker)
            stopped = not any(worker.is_alive() for worker in threads)
            if stopped:
                with self._model_lock:
                    self._model_cache.clear()
                gc.collect()
            return stopped
        self._closed = True
        self._stop_event.set()
        for _ in self._workers:
            self.queue.put(None)
        for _ in self._translation_workers:
            self.translation_queue.put(None)
        deadline = time.monotonic() + max(0.1, timeout)
        threads = [*self._workers, *self._translation_workers]
        if self._status_worker:
            threads.append(self._status_worker)
        for worker in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        stopped = not any(worker.is_alive() for worker in threads)
        if stopped:
            with self._model_lock:
                self._model_cache.clear()
            gc.collect()
        return stopped

    def _translate_segments(
        self,
        segments: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        translate_backend: str = "google",
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        if not segments:
            return
        total = len(segments)
        if progress_callback:
            progress_callback(0, total)
        if source_language == target_language:
            for segment in segments:
                segment.translated_text = segment.text
            if progress_callback:
                progress_callback(total, total)
            return
        backend = (translate_backend or "google").lower()
        if backend == "none":
            for segment in segments:
                segment.translated_text = segment.text
            if progress_callback:
                progress_callback(total, total)
            return
        if backend == "google":
            self._translate_with_google(segments, source_language, target_language, progress_callback)
            return
        if backend == "deepl":
            self._translate_with_deepl(segments, source_language, target_language, progress_callback)
            return
        if backend in {"deepseek", "openai"}:
            self._translate_with_openai(segments, source_language, target_language, progress_callback)
            return
        if backend == "ollama":
            self._translate_with_ollama(segments, source_language, target_language, progress_callback)
            return

        errors: list[str] = []
        for name, runner, available in [
            ("google", self._translate_with_google, True),
            ("deepl", self._translate_with_deepl, bool(self.settings.deepl_api_key)),
            ("deepseek", self._translate_with_openai, bool(self.settings.openai_base_url and self.settings.openai_api_key)),
            ("ollama", self._translate_with_ollama, bool(self.settings.ollama_url)),
        ]:
            if not available:
                errors.append(f"{name}: 未配置")
                continue
            try:
                runner(segments, source_language, target_language, progress_callback)
                return
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        raise RuntimeError("没有可用翻译后端。" + "；".join(errors))

    def test_translation_backend(
        self,
        backend: str,
        text: str = "クッションがいっぱいある、かわいい",
        source_language: str = "ja",
        target_language: str = "zh",
        settings_override: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        tester = object.__new__(SubtitleService)
        tester.settings = self._settings_with_override(settings_override or {})
        segment = SubtitleSegment(start=0, end=1, text=text)
        tester._translate_segments([segment], source_language or "auto", target_language or "zh", backend or "google")
        return {
            "backend": backend or "google",
            "source_text": text,
            "translated_text": segment.translated_text,
            "source_language": source_language or "auto",
            "target_language": target_language or "zh",
        }

    def translate_sample(
        self,
        segments: list[SubtitleSegment],
        backend: str,
        source_language: str = "ja",
        target_language: str = "zh",
        settings_override: dict[str, Any] | None = None,
    ) -> list[SubtitleSegment]:
        tester = object.__new__(SubtitleService)
        tester.settings = self._settings_with_override(settings_override or {})
        translated = [replace(segment) for segment in segments]
        tester._translate_segments(translated, source_language or "auto", target_language or "zh", backend or "deepseek")
        return translated

    def _settings_with_override(self, payload: dict[str, Any]) -> SubtitleSettings:
        values: dict[str, Any] = {}
        mapping = {
            "whisper_model": "default_model",
            "whisper_model_dir": "model_dir",
            "whisper_device": "device",
            "whisper_compute_type": "compute_type",
            "subtitle_output_dir": "default_output_dir",
            "subtitle_api_token": "api_token",
            "subtitle_max_workers": "max_workers",
            "subtitle_path_map": "path_map",
        }
        for key, value in payload.items():
            target = mapping.get(key, key)
            if target not in SubtitleSettings.__dataclass_fields__:
                continue
            if target in {"model_dir", "default_output_dir"}:
                values[target] = Path(str(value)) if value not in (None, "") else None
            elif target == "path_map":
                values[target] = parse_path_map(str(value or ""))
            elif target in {"max_workers", "translation_max_workers", "openai_batch_size", "openai_max_concurrency"}:
                try:
                    values[target] = max(1, int(value))
                except (TypeError, ValueError):
                    pass
            elif target == "openai_context_lines":
                try:
                    values[target] = max(0, int(value))
                except (TypeError, ValueError):
                    pass
            elif target in {"api_token", "deepl_api_key", "openai_api_key"}:
                values[target] = clean_api_secret(value)
            elif target in {"openai_base_url", "ollama_url"}:
                values[target] = normalize_openai_base_url(value) if target == "openai_base_url" else str(value or "").strip().rstrip("/")
            else:
                values[target] = str(value).strip() if isinstance(value, str) else value
        return replace(self.settings, **values)

    def _translate_with_google(
        self,
        segments: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        import httpx

        source = "auto" if source_language == "auto" else source_language
        endpoints = list(
            dict.fromkeys(
                [
                    self.settings.google_translate_url,
                    "https://translate.google.com/translate_a/single",
                    "https://translate.googleapis.com/translate_a/single",
                ]
            )
        )
        translated_count = 0
        errors: list[str] = []
        headers = {
            "User-Agent": "Mozilla/5.0 MediaToolbox/1.0",
            "Accept": "application/json,text/plain,*/*",
        }
        with httpx.Client(timeout=60, headers=headers, follow_redirects=True) as client:
            for index, segment in enumerate(segments, start=1):
                segment_errors: list[str] = []
                for endpoint in endpoints:
                    try:
                        response = client.get(
                            endpoint,
                            params={
                                "client": "gtx",
                                "sl": source,
                                "tl": target_language,
                                "dt": "t",
                                "q": segment.text,
                            },
                        )
                        response.raise_for_status()
                        payload = response.json()
                        parts = payload[0] if payload and isinstance(payload[0], list) else []
                        translated = "".join(str(item[0]) for item in parts if item and item[0])
                        segment.translated_text = translated.strip() or segment.text
                        translated_count += 1
                        break
                    except Exception as exc:
                        segment_errors.append(f"{endpoint}: {exc}")
                if not segment.translated_text:
                    segment.translated_text = segment.text
                    errors.extend(segment_errors[:1])
                if progress_callback:
                    progress_callback(index, len(segments))
        if translated_count == 0 and errors:
            raise RuntimeError("Google 免费翻译不可用：" + "；".join(errors[:3]))

    def _translate_with_deepl(
        self,
        segments: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        import httpx

        if not self.settings.deepl_api_key:
            raise RuntimeError("DeepL API 未配置 DEEPL_API_KEY")
        target = self._deepl_lang(target_language)
        source = "" if source_language == "auto" else self._deepl_lang(source_language)
        headers = {"Authorization": f"DeepL-Auth-Key {self.settings.deepl_api_key}"}
        with httpx.Client(timeout=120) as client:
            for index, segment in enumerate(segments, start=1):
                data = {
                    "text": segment.text,
                    "target_lang": target,
                }
                if source:
                    data["source_lang"] = source
                response = client.post(self.settings.deepl_api_url, headers=headers, data=data)
                response.raise_for_status()
                translations = response.json().get("translations") or []
                segment.translated_text = (translations[0].get("text", "") if translations else "").strip() or segment.text
                if progress_callback:
                    progress_callback(index, len(segments))

    @staticmethod
    def _deepl_lang(language: str) -> str:
        value = (language or "").split("-", 1)[0].upper()
        aliases = {"ZH": "ZH", "ZHO": "ZH", "CHI": "ZH", "JA": "JA", "JP": "JA", "EN": "EN", "KO": "KO"}
        return aliases.get(value, value or "ZH")

    def _translate_with_ollama(
        self,
        segments: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        import httpx

        if not self.settings.ollama_url:
            raise RuntimeError("Ollama 未配置 OLLAMA_URL")
        endpoint = f"{self.settings.ollama_url}/api/generate"
        context_lines = min(4, max(0, int(self.settings.openai_context_lines or 0)))
        system_instruction = (
            "You translate subtitles. Return only the translated subtitle text without quotes, markdown, notes, or explanation. "
            "Use context only to understand the target subtitle; never translate or repeat context lines. "
            "When translating to Chinese, output Chinese only and do not retain Japanese kana, including interjections or sound words. "
            "Preserve the original meaning; never invent actions, relationships, or plot details not present in the source. "
            + self._llm_translation_style_instruction()
        )
        # Ollama is a direct service connection, independent of internet proxies.
        with httpx.Client(timeout=180, trust_env=False) as client:
            for offset, segment in enumerate(segments):
                context = {
                    "before": [item.text for item in segments[max(0, offset - context_lines) : offset]],
                    "after": [item.text for item in segments[offset + 1 : offset + 1 + context_lines]],
                }
                prompt = (
                    f"Translate from {source_language} to {target_language}. "
                    "Context is reference only. Translate only the Target subtitle.\n"
                    f"Context JSON:\n{json.dumps(context, ensure_ascii=False)}\n"
                    f"Target subtitle:\n{segment.text}"
                )
                response = client.post(
                    endpoint,
                    json={
                        "model": self.settings.ollama_model,
                        "system": system_instruction,
                        "prompt": prompt,
                        "stream": False,
                        # Thinking tokens share the short per-cue generation budget.
                        "think": False,
                        "options": {"temperature": 0, "num_predict": self._cue_budget(segment.text)},
                    },
                )
                response.raise_for_status()
                reply = response.json()
                text = str(reply.get("response", "")).strip()
                invalid = (not text or reply.get("done_reason") == "length" or reply.get("done") is False
                           or len(text) > self._cue_budget(segment.text) or "-->" in text)
                if str(target_language).lower().startswith("zh") and (invalid or self.has_kana(text)):
                    segment.translated_text = self.correct_ollama_chinese(
                        client, endpoint, self.settings.ollama_model, segment.text, context,
                    )
                elif invalid:
                    raise RuntimeError("Ollama 单句译文为空、过长或被截断，未发布字幕")
                else:
                    segment.translated_text = text
                if progress_callback:
                    progress_callback(offset + 1, len(segments))

    @staticmethod
    def _cue_budget(source: str) -> int:
        # Limit runaway decoding per cue, independent of the model's context window.
        return max(128, min(1024, len(source) * 4 + 32))

    @staticmethod
    def has_kana(text: str) -> bool:
        return bool(re.search(r"[ぁ-ゖァ-ヺｦ-ﾝ]", text))

    @staticmethod
    def correct_ollama_chinese(client, endpoint: str, model: str, source: str, context: dict[str, list[str]]) -> str:
        """Repair one untranslated cue, retaining the original text and timestamps on failure."""
        budget = SubtitleService._cue_budget(source)
        for index in range(2):
            request = {
                "model": model, "stream": False, "think": False,
                "options": {"temperature": 0, "num_predict": budget},
                "system": (
                    "把目标字幕翻译成简体中文。只翻译目标一句，上下文仅供参考。忠于原意，不补充情节。"
                    "人名用中文译名，语气词和拟声词用中文表达。禁止保留日文假名、原文或说明。"
                    "仅返回包含 translation 字段的 JSON 对象。"
                ),
                "prompt": json.dumps({"上下文": context, "目标字幕": source}, ensure_ascii=False),
                "format": {
                    "type": "object", "required": ["translation"],
                    "properties": {"translation": {"type": "string", "pattern": "^[^ぁ-ゖァ-ヺｦ-ﾝ]+$"}},
                },
            }
            if index:
                # Some local models repeat one JSON object per line until truncated.
                # Ask again for a single sentence. Never salvage partial or concatenated JSON.
                request.pop("format")
                prefix = "日译简中。" if SubtitleService.has_kana(source) else "翻译成简体中文。"
                request["system"] = (prefix + "只返回目标字幕的简体中文译文，不加说明或格式。"
                                     "保留原意及语气。姓名、称谓、语气词请音译成中文，不保留假名。")
            response = client.post(endpoint, json=request)
            response.raise_for_status()
            try:
                reply = response.json()
                if not isinstance(reply, dict) or reply.get("done_reason") == "length" or reply.get("done") is False:
                    continue
                result = reply["response"] if index else json.loads(reply["response"])["translation"]
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(result, str):
                continue
            result = result.strip()
            if (len(result) > budget or SubtitleService.has_kana(result)
                    or "-->" in result or not re.search(r"[一-鿿]", result)):
                continue
            if index and (len(result.splitlines()) != 1 or re.search(r"[{}`]", result)
                          or re.match(r"^(?:译文|翻译|目标字幕|上下文|说明|translation)\s*[:：]", result, re.I)):
                continue
            return " ".join(result.split())
        raise RuntimeError("Ollama 译文仍含日文或格式无效，请检查模型后重试翻译")

    def _translate_with_openai(
        self,
        segments: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        import httpx

        base_url = normalize_openai_base_url(self.settings.openai_base_url)
        api_key = clean_api_secret(self.settings.openai_api_key)
        if not base_url or not api_key:
            raise RuntimeError("DeepSeek/OpenAI 兼容 API 未配置")

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        endpoint = f"{base_url}/chat/completions"
        batch_size = min(12, max(1, int(self.settings.openai_batch_size or 12)))
        max_concurrency = min(2, max(1, int(self.settings.openai_max_concurrency or 1)))
        context_lines = min(4, max(0, int(self.settings.openai_context_lines or 0)))
        batches = [(start, segments[start : start + batch_size]) for start in range(0, len(segments), batch_size)]

        limits = httpx.Limits(max_connections=max_concurrency, max_keepalive_connections=max_concurrency)
        completed = 0
        with httpx.Client(timeout=180, limits=limits) as client:
            if max_concurrency == 1 or len(batches) <= 1:
                translated_batches = []
                for start, batch in batches:
                    result = self._translate_openai_batch_resilient(
                        client,
                        endpoint,
                        headers,
                        start,
                        batch,
                        source_language,
                        target_language,
                        segments[max(0, start - context_lines) : start],
                        segments[start + len(batch) : start + len(batch) + context_lines],
                    )
                    translated_batches.append(result)
                    completed += len(result[1])
                    if progress_callback:
                        progress_callback(completed, len(segments))
            else:
                workers = min(max_concurrency, len(batches))
                translated_batches = []
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    futures = [
                        executor.submit(
                            self._translate_openai_batch_resilient,
                            client,
                            endpoint,
                            headers,
                            start,
                            batch,
                            source_language,
                            target_language,
                            segments[max(0, start - context_lines) : start],
                            segments[start + len(batch) : start + len(batch) + context_lines],
                        )
                        for start, batch in batches
                    ]
                    for future in as_completed(futures):
                        result = future.result()
                        translated_batches.append(result)
                        completed += len(result[1])
                        if progress_callback:
                            progress_callback(completed, len(segments))

        for start, translations in sorted(translated_batches, key=lambda item: item[0]):
            batch = segments[start : start + len(translations)]
            for segment, translated in zip(batch, translations):
                segment.translated_text = str(translated).strip() or segment.text

    def _translate_openai_batch_resilient(
        self,
        client: Any,
        endpoint: str,
        headers: dict[str, str],
        start: int,
        batch: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        context_before: list[SubtitleSegment] | None = None,
        context_after: list[SubtitleSegment] | None = None,
    ) -> tuple[int, list[str]]:
        try:
            return self._translate_openai_batch(
                client,
                endpoint,
                headers,
                start,
                batch,
                source_language,
                target_language,
                context_before,
                context_after,
            )
        except Exception as exc:
            if "authentication failed" in str(exc).lower() or len(batch) <= 1:
                raise
            midpoint = len(batch) // 2
            _, left = self._translate_openai_batch_resilient(
                client, endpoint, headers, start, batch[:midpoint], source_language, target_language, context_before, context_after
            )
            _, right = self._translate_openai_batch_resilient(
                client, endpoint, headers, start + midpoint, batch[midpoint:], source_language, target_language, context_before, context_after
            )
            return start, left + right

    def _translate_openai_batch(
        self,
        client: Any,
        endpoint: str,
        headers: dict[str, str],
        start: int,
        batch: list[SubtitleSegment],
        source_language: str,
        target_language: str,
        context_before: list[SubtitleSegment] | None = None,
        context_after: list[SubtitleSegment] | None = None,
    ) -> tuple[int, list[str]]:
        items = [{"id": start + index, "text": segment.text} for index, segment in enumerate(batch)]
        expected_ids = [str(item["id"]) for item in items]
        context = {
            "before": [segment.text for segment in context_before or []],
            "after": [segment.text for segment in context_after or []],
        }
        payload = {
            "model": self.settings.openai_model,
            "messages": [
                {
                    "role": "system",
                    "content": self._openai_translation_instruction(),
                },
                {
                    "role": "user",
                    "content": (
                        f"Translate from {source_language} to {target_language}. "
                        "Context is reference only; return translations only for Target items. "
                        f"Context JSON:\n{json.dumps(context, ensure_ascii=False)}\n"
                        f"Target JSON array:\n{json.dumps(items, ensure_ascii=False)}"
                    ),
                },
            ],
            "temperature": 0,
        }
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = client.post(endpoint, headers=headers, json=payload)
                if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if response.status_code in {401, 403}:
                    body = (response.text or "").strip().replace("\n", " ")[:240]
                    raise RuntimeError(
                        "DeepSeek/OpenAI authentication failed "
                        f"(HTTP {response.status_code}). Check API Key, account permission, and Base URL. "
                        f"Response: {body or 'empty response'}"
                    )
                response.raise_for_status()
                try:
                    response_payload = response.json()
                except ValueError as exc:
                    body = (response.text or "").strip().replace("\n", " ")[:240]
                    raise RuntimeError(f"DeepSeek/OpenAI 返回的不是 JSON：{body or '空响应'}") from exc
                try:
                    content = response_payload["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError) as exc:
                    body = json.dumps(response_payload, ensure_ascii=False)[:240]
                    raise RuntimeError(f"DeepSeek/OpenAI 返回格式异常：{body}") from exc
                if not str(content or "").strip():
                    raise RuntimeError("DeepSeek/OpenAI 返回了空翻译内容")
                try:
                    translations = self._parse_openai_translation_payload(content, expected_ids)
                except (json.JSONDecodeError, RuntimeError) as exc:
                    snippet = str(content or "").strip().replace("\n", " ")[:240]
                    raise RuntimeError(f"DeepSeek/OpenAI 没有返回可解析的 JSON 数组：{snippet}") from exc
                if len(translations) != len(batch):
                    raise RuntimeError("翻译返回数量和字幕段数量不一致")
                cleaned_translations = [str(item).strip() for item in translations]
                untranslated = [
                    index
                    for index, (segment, translated) in enumerate(zip(batch, cleaned_translations))
                    if self._looks_untranslated_japanese(segment.text, translated, target_language)
                ]
                if untranslated:
                    repaired = self._repair_openai_untranslated_items(
                        client,
                        endpoint,
                        headers,
                        start,
                        batch,
                        cleaned_translations,
                        untranslated,
                        source_language,
                        target_language,
                    )
                    for index, value in repaired.items():
                        cleaned_translations[index] = value
                    untranslated = [
                        index
                        for index, (segment, translated) in enumerate(zip(batch, cleaned_translations))
                        if self._looks_untranslated_japanese(segment.text, translated, target_language)
                    ]
                if untranslated:
                    item_ids = [str(start + index) for index in untranslated[:5]]
                    snippets = " | ".join(batch[index].text.replace("\n", " ")[:36] for index in untranslated[:3])
                    raise RuntimeError(f"翻译后仍残留日文（字幕段 {', '.join(item_ids)}）：{snippets}")
                return start, cleaned_translations
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
        raise last_error or RuntimeError("DeepSeek/OpenAI 翻译失败")

    def _repair_openai_untranslated_items(
        self,
        client: Any,
        endpoint: str,
        headers: dict[str, str],
        start: int,
        batch: list[SubtitleSegment],
        translations: list[str],
        indexes: list[int],
        source_language: str,
        target_language: str,
    ) -> dict[int, str]:
        items = [
            {
                "id": start + index,
                "source": batch[index].text,
                "previous_translation": translations[index],
            }
            for index in indexes
        ]
        expected_ids = [str(item["id"]) for item in items]
        payload = {
            "model": self.settings.openai_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        self._openai_translation_instruction()
                        + " This is a correction pass: the previous result incorrectly retained Japanese kana. "
                        "Translate every supplied source completely into Simplified Chinese. "
                        "Do not copy any Japanese kana into the output, including short interjections, slang, or sound words."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Correct translations from {source_language} to {target_language}. "
                        "Return translations only for these exact ids as one JSON object.\n"
                        f"Items JSON:\n{json.dumps(items, ensure_ascii=False)}"
                    ),
                },
            ],
            "temperature": 0.2,
        }
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = client.post(endpoint, headers=headers, json=payload)
                if response.status_code in {429, 500, 502, 503, 504} and attempt == 0:
                    time.sleep(1.5)
                    continue
                response.raise_for_status()
                response_payload = response.json()
                content = response_payload["choices"][0]["message"]["content"]
                repaired = self._parse_openai_translation_payload(content, expected_ids)
                return {index: str(value).strip() for index, value in zip(indexes, repaired)}
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(1.0)
        raise last_error or RuntimeError("DeepSeek/OpenAI 日文残留纠正失败")

    def _openai_translation_instruction(self) -> str:
        base = (
            "You translate subtitles. Return valid JSON only. "
            "Return one JSON object. Keys must be the exact input ids as strings. "
            "Values must be translated subtitle text. Translate every item, including short, repeated, or unclear lines. "
            "Do not merge, omit, renumber, add markdown, add notes, or keep source text unless it is already in the target language. "
            "When translating to Chinese, output Chinese only and do not retain Japanese kana, including interjections or sound words. "
            "Preserve the original meaning; never invent actions, relationships, or plot details not present in the source. "
        )
        return base + self._llm_translation_style_instruction()

    def _llm_translation_style_instruction(self) -> str:
        """Build the style instruction shared by remote and local LLM translators."""
        style = str(self.settings.openai_translation_style or "adult_natural").strip().lower()
        intensity = str(self.settings.openai_style_intensity or "medium").strip().lower()
        if style == "faithful":
            style_prompt = "Use faithful, concise and natural spoken Chinese without additional embellishment."
        elif style == "seductive":
            strength = {
                "restrained": "Keep the wording suggestive but restrained.",
                "strong": "When the source supports it, use notably teasing, sensual and emotionally charged spoken Chinese.",
            }.get(intensity, "When the source supports it, use playful and sensual spoken Chinese with clear emotional tone.")
            style_prompt = (
                "The material may contain consensual adult dialogue between adults. "
                "Render intimate or flirtatious lines as natural adult spoken Chinese. "
                + strength
                + " Do not intensify neutral lines or add explicit details absent from the source."
            )
        else:
            style_prompt = (
                "The material may contain consensual adult dialogue between adults. "
                "When the source is intimate, flirtatious, commanding, or emotionally expressive, "
                "use natural adult spoken Chinese that preserves that tone without adding new detail."
            )
        glossary = str(self.settings.openai_glossary or "").strip()
        if glossary:
            style_prompt += (
                " Apply the following preferred terminology only when it matches the source meaning; "
                f"do not force it into unrelated lines:\n{glossary}"
            )
        return style_prompt

    @staticmethod
    def _parse_openai_translation_payload(content: str, expected_ids: list[str] | None = None) -> list[Any]:
        text = str(content or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        object_start = text.find("{")
        object_end = text.rfind("}")
        array_start = text.find("[")
        array_end = text.rfind("]")
        if object_start >= 0 and object_end > object_start and (array_start < 0 or object_start < array_start):
            text = text[object_start : object_end + 1]
        elif array_start >= 0 and array_end > array_start:
            text = text[array_start : array_end + 1]
        payload = json.loads(text)
        if isinstance(payload, dict):
            if expected_ids is None:
                return list(payload.values())
            missing = [item_id for item_id in expected_ids if item_id not in payload]
            if missing:
                raise RuntimeError(f"translation response missing ids: {', '.join(missing[:5])}")
            return [payload[item_id] for item_id in expected_ids]
        if not isinstance(payload, list):
            raise RuntimeError("翻译返回不是 JSON array")
        return payload

    @staticmethod
    def _parse_openai_translation_array(content: str) -> list[Any]:
        return SubtitleService._parse_openai_translation_payload(content)

    @staticmethod
    def _looks_untranslated_japanese(source: str, translated: str, target_language: str) -> bool:
        if not str(target_language or "").lower().startswith("zh"):
            return False
        kana = set(
            "ぁあぃいぅうぇえぉおかがきぎくぐけげこごさざしじすずせぜそぞただちぢっつづてでとどなにぬねの"
            "はばぱひびぴふぶぷへべぺほぼぽまみむめもゃやゅゆょよらりるれろゎわゐゑをん"
            "ァアィイゥウェエォオカガキギクグケゲコゴサザシジスズセゼソゾタダチヂッツヅテデトドナニヌネノ"
            "ハバパヒビピフブプヘベペホボポマミムメモャヤュユョヨラリルレロヮワヰヱヲンヴー"
        )
        return any(char in kana for char in str(source or "")) and any(char in kana for char in str(translated or ""))

    def _update(self, job_id: str, **changes: Any) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job_id in self.cancelled_jobs or job.status == "cancelled":
                return
            for key, value in changes.items():
                setattr(job, key, value)
            job.updated_at = time.time()
            self._save_jobs_locked()

    def _is_cancelled(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            return job_id in self.cancelled_jobs or not job or job.status == "cancelled"

    def _load_jobs(self) -> None:
        if not self.jobs_path.exists():
            return
        try:
            raw_jobs = json.loads(self.jobs_path.read_text(encoding="utf-8"))
            if not isinstance(raw_jobs, list):
                raise ValueError("字幕任务列表格式错误")
        except ValueError:
            damaged = self.jobs_path.with_name(f"subtitle_jobs.{uuid.uuid4().hex}.corrupt")
            self.jobs_path.rename(damaged)
            logging.getLogger(__name__).warning("字幕任务列表损坏，已保留原文件 %s", damaged)
            return
        interrupted = False
        for raw_job in raw_jobs:
            try:
                job = SubtitleJob(**raw_job)
                if not isinstance(job.id, str) or not job.id or not isinstance(job.status, str):
                    raise ValueError("无效的字幕任务")
                job.created_at = float(job.created_at)
                job.updated_at = float(job.updated_at)
            except (TypeError, ValueError):
                logging.getLogger(__name__).warning("跳过损坏的字幕任务记录")
                continue
            if job.status in {"queued", "running", "translating"}:
                job.status = "failed"
                job.error = job.message = "服务重启后任务已中断，请重新提交"
                job.finished_at = job.updated_at = time.time()
                interrupted = True
            self.jobs[job.id] = job
        if interrupted:
            self._save_jobs_locked()

    def _save_jobs_locked(self) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        payload = [asdict(job) for job in sorted(self.jobs.values(), key=lambda item: item.created_at)]
        _atomic_write_text(self.jobs_path, json.dumps(payload, ensure_ascii=False, indent=2))
