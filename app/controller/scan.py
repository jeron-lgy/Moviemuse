"""Scan selection and duplicate scan endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import RedirectResponse

from ..shared.runtime import is_relative_to, is_under_any, resolved_roots, settings
from .scan_state import scan_cache
from .scanner import ScanResult, analyze_video, build_scan_result, in_recycle_dir
from .duplicate_evidence import describe_groups
from .system_settings import SystemSettingsService


PLAYBACK = ("moviemuse/library", "study_h265", "processed", "study3", "jav/app")


def exclusions(roots, trash):
    return [trash] + [base / name for base in roots for name in
                      ("moviemuse/processing", "moviemuse/downloads", "moviemuse/trash", "trash")]


def playback_dirs(roots, trash):
    return selected_scan_dirs(roots, [str(base / name) for base in roots for name in PLAYBACK],
                              exclusions(roots, trash))


def selectable_scan_dirs(media_dirs: list[Path], excluded_dirs: list[Path] | None = None) -> list[Path]:
    choices: list[Path] = []
    excluded_roots = resolved_roots(excluded_dirs or [])
    for media_dir in media_dirs:
        if not media_dir.exists() or not media_dir.is_dir():
            continue
        for child in sorted(media_dir.iterdir(), key=lambda item: item.name.lower()):
            try:
                child_path = child.resolve()
            except OSError:
                child_path = child.absolute()
            if (not child.is_symlink() and child.is_dir() and not in_recycle_dir(child) and child.name != "moviemuse"
                    and not is_under_any(child_path, excluded_roots)):
                choices.append(child)
    return choices


def selected_scan_dirs(
    media_dirs: list[Path],
    raw_dirs: list[str],
    excluded_dirs: list[Path] | None = None,
) -> list[Path]:
    if not raw_dirs:
        return []
    roots = [media_dir.resolve() for media_dir in media_dirs if media_dir.exists()]
    excluded_roots = resolved_roots(excluded_dirs or [])
    selected: list[Path] = []
    for raw_dir in raw_dirs:
        candidate = Path(raw_dir).resolve()
        if (candidate.is_dir() and not in_recycle_dir(candidate) and any(candidate != root and is_relative_to(candidate, root)
                                      and candidate != root / "moviemuse" for root in roots)
                and not is_under_any(candidate, excluded_roots)):
            selected.append(candidate)
    return selected


def current_files(result, roots, trash):
    """Filter stale cached paths without changing the persisted scan or launching a scan."""
    excluded = exclusions(roots, trash)
    files = []
    for item in result.files:
        for path in (item.path, *map(Path, item.linked_paths)):
            try:
                if (in_recycle_dir(path) or not is_under_any(path, roots) or is_under_any(path, excluded)
                        or not path.is_file() or path.is_symlink()):
                    continue
                files.append(item if path == item.path and path.stat().st_size == item.size_bytes else analyze_video(path))
            except OSError:
                continue
    return build_scan_result(files, list(result.scanned_dirs), list(result.missing_dirs))


def scan_dir_identity(path: Path) -> str:
    try:
        return str(path.resolve()).casefold()
    except OSError:
        return str(path.absolute()).casefold()


def scan_file_payload(file: Any) -> dict[str, object]:
    return {
        "path": str(file.path),
        "name": file.path.name,
        "title": file.title,
        "year": file.year,
        "size_bytes": file.size_bytes,
        "size_label": file.size_label,
        "resolution": file.resolution,
        "source_tag": file.source_tag,
        "uncensored": file.uncensored,
        "ignored": file.ignored,
        "subtitle_kind": file.subtitle_kind,
        "subtitle_label": file.subtitle_label,
        "srt_count": file.srt_count,
        "srt_label": file.srt_label,
        "subtitles": [str(sub.path) for sub in file.subtitles],
        "group_key": file.group_key,
        "group_source": file.group_source,
        "linked_paths": list(file.linked_paths),
        "cover_path": str(file.cover_path) if file.cover_path else None,
    }


def scan_group_payload(group: Any) -> dict[str, object]:
    return {
        "key": group.key,
        "title": group.title,
        "year": group.year,
        "source": group.source,
        "cover_path": str(group.cover_path) if group.cover_path else None,
        "files": [scan_file_payload(file) for file in group.files],
    }


def register_scan_routes(
    app: FastAPI,
    *,
    get_system_settings_service: Callable[[], SystemSettingsService],
    app_log: Callable[..., None],
    send_notification_event: Callable[..., Any],
    completed_tasks: Callable = tuple,
) -> None:
    def saved_duplicate_scan_dirs(media_dirs: list[Path], trash_dir: Path) -> list[Path]:
        settings_data = get_system_settings_service().duplicate_scan()
        raw_dirs = settings_data.get("selected_scan_dirs")
        if not isinstance(raw_dirs, list):
            raw_dirs = []
        selected: list[Path] = []
        seen: set[str] = set()
        for path in selected_scan_dirs(media_dirs, [str(item) for item in raw_dirs], exclusions(media_dirs, trash_dir)):
            key = scan_dir_identity(path)
            if key not in seen:
                selected.append(path)
                seen.add(key)
        return selected

    def save_duplicate_scan_dirs(media_dirs: list[Path], trash_dir: Path, raw_dirs: list[str], allow_empty: bool = False) -> list[Path]:
        selected: list[Path] = []
        seen: set[str] = set()
        for path in selected_scan_dirs(media_dirs, raw_dirs, exclusions(media_dirs, trash_dir)):
            key = scan_dir_identity(path)
            if key not in seen:
                selected.append(path)
                seen.add(key)
        if not selected and not allow_empty:
            raise HTTPException(status_code=400, detail="请至少选择一个媒体子目录")
        get_system_settings_service().update_duplicate_scan([str(path) for path in selected])
        return selected

    def notify_scan_completed(snapshot: Any) -> None:
        try:
            result = getattr(snapshot, "result", None)
            status = str(getattr(snapshot, "status", "") or "")
            if status == "completed" and result:
                send_notification_event("scan_completed", {
                    "status": "completed",
                    "title": "重复视频扫描完成",
                    "detail": f"扫描 {result.total_files} 个文件，发现 {len(result.groups)} 组重复、{result.duplicate_files} 个重复文件",
                    "total_files": result.total_files,
                    "duplicate_groups": len(result.groups),
                    "duplicate_files": result.duplicate_files,
                })
            elif status == "failed":
                send_notification_event("task_failed", {
                    "status": "failed",
                    "title": "重复视频扫描失败",
                    "detail": str(getattr(snapshot, "error", "") or "扫描失败"),
                })
        except Exception as exc:
            app_log("error", "notification", "扫描完成通知失败", {"error": str(exc)})

    @app.get("/api/scan")
    def api_scan(compact: bool = False) -> dict[str, object]:
        media_dirs, trash_dir, data_dir = settings()
        scan_cache.configure(data_dir)
        snapshot = scan_cache.snapshot()
        scan_alive = scan_cache.scan_alive()
        scan_stale = scan_cache.scan_stale()
        result = snapshot.result or ScanResult(tuple(), 0, 0, tuple(media_dirs), tuple(), tuple())
        if snapshot.status == "running":
            result = ScanResult((), 0, 0, snapshot.scanned_dirs)
        elif result.files and not compact:
            result = current_files(result, media_dirs, trash_dir)
        groups = [] if compact else [scan_group_payload(group) for group in result.groups]
        if groups:
            describe_groups(groups, data_dir, completed_tasks())
        duplicate_group_keys = {group.key for group in result.groups}
        scan_choices = selectable_scan_dirs(media_dirs, exclusions(media_dirs, trash_dir))
        saved_scan_dirs = saved_duplicate_scan_dirs(media_dirs, trash_dir)
        playback = playback_dirs(media_dirs, trash_dir)
        scan_choices = list(dict.fromkeys(scan_choices + playback + saved_scan_dirs))
        return {
            "status": snapshot.status,
            "mode": snapshot.mode,
            "started_at": snapshot.started_at,
            "finished_at": snapshot.finished_at,
            "error": snapshot.error,
            "progress": snapshot.progress,
            "processed_files": snapshot.processed_files,
            "scan_total_files": snapshot.total_files,
            "reused_files": snapshot.reused_files,
            "changed_files": snapshot.changed_files,
            "missing_files": snapshot.missing_files,
            "changed_paths": list(snapshot.changed_paths),
            "current_path": snapshot.current_path,
            "last_progress_at": snapshot.last_progress_at,
            "scan_alive": scan_alive,
            "scan_stale": scan_stale,
            "can_reset": snapshot.status == "running",
            "can_cancel": snapshot.status == "running",
            "active_scan_dirs": [str(path) for path in snapshot.scanned_dirs],
            "playback_dirs": list(map(str, playback)),
            "selectable_scan_dirs": [str(path) for path in scan_choices],
            "selected_scan_dirs": [str(path) for path in saved_scan_dirs],
            "total_files": result.total_files,
            "duplicate_groups": len(result.groups),
            "duplicate_files": result.duplicate_files,
            "scanned_dirs": [str(path) for path in result.scanned_dirs],
            "missing_dirs": [str(path) for path in result.missing_dirs],
            "files": [] if compact else [scan_file_payload(file) for file in result.files],
            "groups": groups,
            "single_files": [] if compact else [
                scan_file_payload(file)
                for file in result.files
                if file.group_key not in duplicate_group_keys
            ],
        }

    @app.get("/api/scan/children")
    def children(path: str):
        roots, trash, _ = settings()
        allowed = selected_scan_dirs(roots, [path], exclusions(roots, trash))
        if not allowed:
            raise HTTPException(400, "目录超出扫描范围")
        return {"paths": list(map(str, selectable_scan_dirs(allowed, exclusions(roots, trash))))}

    @app.post("/api/scan/selection")
    def api_save_scan_selection(paths: list[str] = Form(default=[])) -> dict[str, object]:
        media_dirs, trash_dir, _ = settings()
        selected = save_duplicate_scan_dirs(media_dirs, trash_dir, paths, allow_empty=True)
        return {
            "status": "saved",
            "selected_scan_dirs": [str(path) for path in selected],
        }

    @app.post("/api/scan/run")
    def api_scan_run(paths: list[str] = Form(default=[]), mode: str = Form(default="incremental")) -> dict[str, object]:
        media_dirs, trash_dir, data_dir = settings()
        scan_cache.configure(data_dir)
        scan_dirs = save_duplicate_scan_dirs(media_dirs, trash_dir, paths)
        scan_mode = "full" if mode == "full" else "incremental"
        started = scan_cache.start(scan_dirs, force=False, mode=scan_mode, excluded_dirs=exclusions(media_dirs, trash_dir), completion_callback=notify_scan_completed)
        if not started:
            raise HTTPException(status_code=409, detail="已有扫描任务在运行")
        return {"status": "running", "started": started, "mode": scan_mode, "scan_dirs": [str(path) for path in scan_dirs]}

    @app.post("/api/scan/cancel")
    def api_scan_cancel() -> dict[str, object]:
        _, _, data_dir = settings()
        scan_cache.configure(data_dir)
        cancelled = scan_cache.cancel_running()
        snapshot = scan_cache.snapshot()
        return {
            "status": snapshot.status,
            "cancelled": cancelled,
            "error": snapshot.error,
        }

    @app.post("/api/scan/reset")
    def api_scan_reset() -> dict[str, object]:
        _, _, data_dir = settings()
        scan_cache.configure(data_dir)
        reset = scan_cache.reset_running()
        snapshot = scan_cache.snapshot()
        return {
            "status": snapshot.status,
            "reset": reset,
            "error": snapshot.error,
        }

    @app.post("/scan/run")
    def scan_run(paths: list[str] = Form(default=[]), mode: str = Form(default="incremental")) -> RedirectResponse:
        media_dirs, trash_dir, data_dir = settings()
        scan_cache.configure(data_dir)
        scan_dirs = selected_scan_dirs(media_dirs, paths, exclusions(media_dirs, trash_dir))
        if scan_dirs:
            scan_cache.start(
                scan_dirs,
                force=False,
                mode="full" if mode == "full" else "incremental",
                excluded_dirs=exclusions(media_dirs, trash_dir),
                completion_callback=notify_scan_completed,
            )
        return RedirectResponse("/", status_code=303)
