"""Read local SRT samples and compare translation settings."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request

from . import remote
from ...shared.access import require_subtitle_token
from ...shared.compute_settings import restore_secret_placeholders
from ...shared.runtime import compute_node_only, is_relative_to, is_under_any, resolved_roots, settings
from ...shared.subtitle_runtime import SubtitleRuntime
from ...shared.subtitle_service import SubtitleSegment, load_compute_config, read_srt, translation_source_text


def media_srt_file(raw_path: str) -> Path:
    media_dirs, trash_dir, _ = settings()
    try:
        candidate = Path(raw_path).resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取字幕路径: {exc}") from exc
    if candidate.suffix.lower() != ".srt":
        raise HTTPException(status_code=400, detail="仅支持选择 .srt 字幕文件")
    roots = resolved_roots([path for path in media_dirs if path.exists()])
    excluded = resolved_roots([trash_dir])
    if not roots or not any(is_relative_to(candidate, root) for root in roots):
        raise HTTPException(status_code=400, detail="字幕文件必须位于已挂载媒体目录中")
    if is_under_any(candidate, excluded):
        raise HTTPException(status_code=400, detail="不读取回收站内的字幕文件")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="字幕文件不存在")
    return candidate


@dataclass
class TranslationComparison:
    subtitle_runtime: SubtitleRuntime

    async def api_test_translate_backend(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="翻译测试请求格式不正确")
        if remote.backend_url():
            payload = dict(payload)
            if isinstance(payload.get("settings"), dict):
                payload["settings"] = restore_secret_placeholders(payload["settings"], load_compute_config(settings()[2]))
            return remote.remote_post_json("/api/subtitle/translate/test", payload, timeout=180)

        backend = str(payload.get("backend") or payload.get("translate_backend") or "google").strip().lower()
        if backend not in {"google", "deepl", "deepseek", "openai", "ollama"}:
            raise HTTPException(status_code=400, detail=f"不支持的翻译后端: {backend}")
        text = str(payload.get("text") or "クッションがいっぱいある、かわいい")
        source_language = str(payload.get("source_language") or "ja")
        target_language = str(payload.get("target_language") or "zh")
        settings_override = payload.get("settings")
        if settings_override is not None and not isinstance(settings_override, dict):
            raise HTTPException(status_code=400, detail="翻译设置格式不正确")
        if isinstance(settings_override, dict):
            settings_override = restore_secret_placeholders(settings_override, load_compute_config(settings()[2]))
        try:
            result = self.subtitle_runtime.get_subtitle_service().test_translation_backend(
                backend=backend,
                text=text,
                source_language=source_language,
                target_language=target_language,
                settings_override=settings_override or {},
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"status": "ok", **result}

    async def api_load_compare_sample(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="样本请求格式不正确")
        path = media_srt_file(str(payload.get("path") or "").strip())
        try:
            start = max(0, int(payload.get("start") or 0))
            requested_count = int(payload.get("count") or 20)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="字幕截取范围不正确") from exc
        count = 40 if requested_count == 40 else 20
        text_mode = "full" if str(payload.get("text_mode") or "").strip().lower() == "full" else "auto"
        source_language = str(payload.get("source_language") or "ja")
        target_language = str(payload.get("target_language") or "zh")
        segments = read_srt(path)
        if not segments:
            raise HTTPException(status_code=400, detail="字幕文件没有可读取的字幕段")
        selected = segments[start : start + count]
        if not selected:
            raise HTTPException(status_code=400, detail="起始序号超出字幕范围")
        prepared: list[dict[str, object]] = []
        extracted_count = 0
        for index, segment in enumerate(selected):
            text, extracted = (
                translation_source_text(segment.text, source_language, target_language)
                if text_mode == "auto"
                else (segment.text, False)
            )
            extracted_count += int(extracted)
            prepared.append(
                {
                    "index": start + index + 1,
                    "start": segment.start,
                    "end": segment.end,
                    "text": text,
                    "display_text": segment.text,
                    "source_extracted": extracted,
                }
            )
        return {
            "status": "ok",
            "path": str(path),
            "total": len(segments),
            "start": start,
            "count": len(selected),
            "text_mode": text_mode,
            "extracted_count": extracted_count,
            "segments": prepared,
        }

    async def api_compare_deepseek_translation(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="翻译对比请求格式不正确")
        if remote.backend_url():
            return remote.remote_post_json("/api/subtitle/translate/compare", payload, timeout=300)

        raw_segments = payload.get("segments")
        raw_variants = payload.get("variants")
        if not isinstance(raw_segments, list) or not raw_segments or len(raw_segments) > 40:
            raise HTTPException(status_code=400, detail="请选择 1 至 40 段字幕进行对比")
        if not isinstance(raw_variants, list) or not 1 <= len(raw_variants) <= 2:
            raise HTTPException(status_code=400, detail="每次最多比较两个翻译方案")
        segments: list[SubtitleSegment] = []
        for item in raw_segments:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                raise HTTPException(status_code=400, detail="字幕样本格式不正确")
            segments.append(
                SubtitleSegment(
                    start=float(item.get("start") or 0),
                    end=float(item.get("end") or 0),
                    text=str(item["text"]),
                )
            )
        source_language = str(payload.get("source_language") or "ja")
        target_language = str(payload.get("target_language") or "zh")
        results: list[dict[str, object]] = []
        for index, variant in enumerate(raw_variants):
            if not isinstance(variant, dict):
                raise HTTPException(status_code=400, detail="翻译方案格式不正确")
            settings_override = variant.get("settings")
            if settings_override is not None and not isinstance(settings_override, dict):
                raise HTTPException(status_code=400, detail="翻译方案设置格式不正确")
            started = time.perf_counter()
            try:
                translated = self.subtitle_runtime.get_subtitle_service().translate_sample(
                    segments=segments,
                    backend="deepseek",
                    source_language=source_language,
                    target_language=target_language,
                    settings_override=settings_override or {},
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"方案 {variant.get('label') or index + 1} 翻译失败: {exc}") from exc
            results.append(
                {
                    "id": str(variant.get("id") or index),
                    "label": str(variant.get("label") or f"方案 {index + 1}"),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000),
                    "translations": [segment.translated_text for segment in translated],
                }
            )
        return {"status": "ok", "variants": results}

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route(
            "/api/subtitle/translate/test", self.api_test_translate_backend,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
        if not compute_node_only():
            app.add_api_route("/api/subtitle/compare/sample", self.api_load_compare_sample, methods=["POST"])
        app.add_api_route(
            "/api/subtitle/translate/compare", self.api_compare_deepseek_translation,
            methods=["POST"],
            dependencies=[Depends(require_subtitle_token)],
        )
