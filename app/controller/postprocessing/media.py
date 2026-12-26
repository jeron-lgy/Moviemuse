"""Check output paths, preserve sidecars and manage reversible media moves."""

from __future__ import annotations

import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...shared.jobs import SUBTITLE_FILE_KINDS
from ...shared.runtime import settings
from ...shared.transcode_output import file_identity, publish_output, staging_path
from ...shared.transcode_storage import SpaceReservation, check_space
from ..catalog import canonical_av_id
from ..dependencies import ControllerServices
from ..media_paths import (
    POSTPROCESS_METADATA_IMAGE_EXTENSIONS,
    POSTPROCESS_METADATA_IMAGE_SUFFIXES,
    VIDEO_EXTENSIONS,
    normalize_media_path,
)
from ..moves import move_result_payload
from ..path_mapping import rewrite_backend_path_to_console
from ..postprocess_service import DEFAULT_POSTPROCESS_DOWNLOAD_DIR, DEFAULT_POSTPROCESS_OUTPUT_DIR
from ..scanner import detect_catalog_number
from ..storage import MoveRequest, Storage


def build_postprocess_output_path(task: dict[str, Any], settings_payload: dict[str, Any]) -> str:
    input_path = Path(str(task.get("input_path") or ""))
    av_id = canonical_av_id(task.get("av_id")) or canonical_av_id(detect_catalog_number(input_path.stem)) or str(input_path.stem or "unknown").upper()
    filename = input_path.name if input_path.suffix.lower() in VIDEO_EXTENSIONS else f"{input_path.stem or av_id}.mkv"
    output_dir = Path(str(settings_payload.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR)) / av_id
    return str(output_dir / filename)


def build_postprocess_original_output_path(task: dict[str, Any], settings_payload: dict[str, Any], source_path: str) -> str:
    source = Path(str(source_path or task.get("input_path") or ""))
    av_id = canonical_av_id(task.get("av_id")) or canonical_av_id(detect_catalog_number(source.stem)) or str(source.stem or "unknown").upper()
    filename = source.name if source.suffix.lower() in VIDEO_EXTENSIONS else f"{source.stem or av_id}.mkv"
    output_dir = Path(str(settings_payload.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR)) / av_id
    return str(output_dir / filename)


def prepare_remote_output_path(path: str) -> dict[str, object]:
    """Prepare only the exact Worker output directory for group-writable SMB access."""
    target = Path(path)
    parent = target.parent
    parent_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    result: dict[str, object] = {
        "path": str(target),
        "directory": str(parent),
        "directory_created": not parent_existed,
        "permissions_changed": False,
    }
    if os.name == "nt":
        return result
    try:
        parent_mode = stat.S_IMODE(parent.stat().st_mode)
        # SMB clients also need to enumerate the staging directory. A retry
        # may inherit an existing 0730 directory created with a strict umask.
        required_parent_bits = stat.S_IRWXG
        desired_parent_mode = parent_mode | required_parent_bits
        if parent_mode & required_parent_bits != required_parent_bits:
            parent.chmod(desired_parent_mode)
            result["permissions_changed"] = True
        result["directory_mode"] = oct(stat.S_IMODE(parent.stat().st_mode))
        if target.exists() and target.is_file() and target.stat().st_size == 0:
            target_mode = stat.S_IMODE(target.stat().st_mode)
            desired_target_mode = target_mode | stat.S_IWGRP
            if not target_mode & stat.S_IWGRP:
                target.chmod(desired_target_mode)
                result["permissions_changed"] = True
            result["empty_output_mode"] = oct(stat.S_IMODE(target.stat().st_mode))
    except OSError as exc:
        raise RuntimeError(f"无法为 Windows 算力端准备输出目录 {parent}: {exc}") from exc
    return result


def ensure_managed_subtitle_product(
    subtitle_path: str,
    product_path: str,
    language_tag: str = "zh-CN",
) -> str:
    subtitle = Path(subtitle_path)
    product = Path(product_path)
    if not subtitle.exists() or not product.exists():
        return subtitle_path
    suffix = subtitle.suffix.lower() or ".srt"
    target = product.parent / f"{product.stem}.{language_tag}{suffix}"
    try:
        if subtitle.resolve() == target.resolve():
            return str(subtitle)
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(subtitle, target)
    return str(target)


def _copy_seed_sidecar(source: Path, target: Path) -> None:
    """Publish an independent copy without overwriting artwork or modifying a seeded file."""
    before = file_identity(source)
    temporary = staging_path(target)
    writer = temporary.open("xb")
    try:
        with writer, source.open("rb") as reader:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())
        copied = file_identity(temporary)
        if before != file_identity(source) or copied["size"] != before["size"]:
            raise ValueError("复制期间刮削元数据发生变化")
        publish_output(temporary, target, copied)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def sync_postprocess_metadata_sidecars(
    task: dict[str, Any], product_path: str, *, keep_source: bool,
) -> dict[str, Any]:
    source = Path(str(task.get("input_path") or ""))
    product = Path(product_path)
    payload: dict[str, Any] = {
        "source": str(source),
        "target_dir": str(product.parent),
        "moved": [],
        "copied": [],
        "skipped": [],
        "missing": [],
    }
    if not source.parent.exists() or not product.parent.exists():
        payload["status"] = "skipped"
        payload["reason"] = "source_or_target_dir_missing"
        return payload

    av_id = str(task.get("av_id") or source.stem or product.stem or "").upper()
    prefixes: list[str] = []
    for prefix in (source.stem, av_id):
        prefix = str(prefix or "").strip()
        if prefix and Path(prefix).name == prefix and prefix not in prefixes:
            prefixes.append(prefix)

    wanted: list[tuple[str, str, tuple[str, ...]]] = [("nfo", "", (".nfo",))]
    wanted.extend((kind, f"-{kind}", POSTPROCESS_METADATA_IMAGE_EXTENSIONS) for kind in POSTPROCESS_METADATA_IMAGE_SUFFIXES)

    for kind, name_suffix, extensions in wanted:
        found: Path | None = None
        for prefix in prefixes:
            for extension in extensions:
                candidate = source.parent / f"{prefix}{name_suffix}{extension}"
                if candidate.exists() and candidate.is_file():
                    found = candidate
                    break
            if found:
                break
        if not found:
            payload["missing"].append(kind)
            continue

        target = product.parent / found.name
        if keep_source and (found.is_symlink() or not found.stat().st_size):
            payload["skipped"].append({"kind": kind, "path": str(found), "reason": "invalid_sidecar"})
            continue
        try:
            if found.resolve() == target.resolve():
                payload["skipped"].append({"kind": kind, "path": str(found), "reason": "already_in_place"})
                continue
        except OSError:
            pass
        target.parent.mkdir(parents=True, exist_ok=True)
        entry = {"kind": kind, "source": str(found), "target": str(target)}
        if os.path.lexists(target):
            payload["skipped"].append({**entry, "reason": "target_exists"})
            continue
        if keep_source:
            try:
                _copy_seed_sidecar(found, target)
            except FileExistsError:
                payload["skipped"].append({**entry, "reason": "target_exists"})
                continue
        else:
            shutil.move(str(found), str(target))
        payload["copied" if keep_source else "moved"].append(entry)

    payload["status"] = "ok" if payload["moved"] or payload["copied"] or payload["skipped"] else "missing"
    return payload


def subtitle_job_from_worker_result(worker_result: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(worker_result, dict):
        return {}
    job = worker_result.get("subtitle_job")
    return job if isinstance(job, dict) else {}


def ensure_managed_vtt_product(worker_result: dict[str, Any] | None, product_path: str) -> str:
    job = subtitle_job_from_worker_result(worker_result)
    vtt_path = str(job.get("translated_vtt") or job.get("original_vtt") or "").strip()
    if not vtt_path:
        return ""
    return ensure_managed_subtitle_product(rewrite_backend_path_to_console(vtt_path) or vtt_path, product_path)


def pick_subtitle_output(job: dict[str, Any]) -> str:
    for key in ("translated_srt", "bilingual_srt", "original_srt"):
        value = str(job.get(key) or "")
        if value:
            return value
    return ""


def file_stat_payload(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {"file_size": int(stat.st_size), "mtime": float(stat.st_mtime)}


def path_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def unraid_disk_roots_for_postprocess() -> list[Path]:
    root = Path(os.getenv("UNRAID_MOUNT_ROOT", "/unraid"))
    if os.name == "nt" or not root.exists():
        return []
    roots: list[Path] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        name = child.name.lower()
        if name.startswith("disk") or name.startswith("cache"):
            roots.append(child)
    return sorted(roots, key=lambda item: item.name)


def postprocess_unraid_relative(root: Path, kind: str) -> Path:
    env_key = "POSTPROCESS_DOWNLOAD_UNRAID_RELATIVE" if kind == "download" else "POSTPROCESS_OUTPUT_UNRAID_RELATIVE"
    configured = str(os.getenv(env_key, "") or "").strip().strip("/\\")
    if configured:
        return Path(configured)
    root_text = str(root).replace("\\", "/").rstrip("/")
    media_dirs, _, _ = settings()
    for media_dir in media_dirs or [Path("/media")]:
        media_text = str(media_dir).replace("\\", "/").rstrip("/")
        if not media_text:
            continue
        if root_text == media_text:
            return Path(media_dir.name)
        if root_text.startswith(media_text + "/"):
            suffix = root_text[len(media_text) :].strip("/")
            return Path(media_dir.name, *suffix.split("/")) if suffix else Path(media_dir.name)
    if kind == "output" and root.name == "压制":
        return Path("media") / root.name
    return Path(root.name)


def try_unraid_postprocess_fast_move(
    *,
    source: Path,
    logical_target: Path,
    root: Path,
    relative: Path,
    kind: str,
    trash_relative: Path,
) -> dict[str, Any] | None:
    root_relative = postprocess_unraid_relative(root, kind)
    for disk_root in unraid_disk_roots_for_postprocess():
        physical_source = disk_root / root_relative / relative
        if not physical_source.exists():
            continue
        physical_target = disk_root / Path(os.getenv("UNRAID_TRASH_RELATIVE", "media/trash")) / trash_relative
        if physical_target.exists():
            raise RuntimeError(f"同盘快速回收目标已存在: {physical_target}")
        physical_target.parent.mkdir(parents=True, exist_ok=True)
        physical_source.rename(physical_target)
        return {
            "source": str(source),
            "target": str(logical_target),
            "status": "moved",
            "reason": "同盘快速移动",
            "mode": "fast",
            "physical_source": str(physical_source),
            "physical_target": str(physical_target),
        }
    return None


def validate_managed_version_trashable(version: dict[str, Any], settings_payload: dict[str, Any]) -> dict[str, Any]:
    source = Path(str(version.get("path") or ""))
    output_root = Path(str(settings_payload.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
    if str(version.get("generated_by") or "") != "moviemuse":
        raise RuntimeError("旧版本不是 MovieMuse 托管版本，拒绝移动")
    if not path_under(source, output_root):
        raise RuntimeError("旧版本路径不在托管输出目录，拒绝移动")
    if not source.exists() or not source.is_file():
        raise RuntimeError("旧版本文件不存在，拒绝移动")
    recorded_size = int(version.get("file_size") or 0)
    recorded_mtime = float(version.get("mtime") or 0)
    current = source.stat()
    if recorded_size and int(current.st_size) != recorded_size:
        raise RuntimeError("旧版本文件大小与版本记录不一致，拒绝移动")
    if recorded_mtime and abs(float(current.st_mtime) - recorded_mtime) > 2:
        raise RuntimeError("旧版本 mtime 与版本记录不一致，拒绝移动")
    relative = source.resolve().relative_to(output_root.resolve())
    return {
        "source": source,
        "output_root": output_root,
        "relative": relative,
        "file_size": int(current.st_size),
        "mtime": float(current.st_mtime),
    }


def move_managed_version_to_trash(version: dict[str, Any], settings_payload: dict[str, Any]) -> dict[str, Any]:
    validation = validate_managed_version_trashable(version, settings_payload)
    source = validation["source"]
    output_root = validation["output_root"]
    relative = validation["relative"]
    media_dirs, trash_dir, data_dir = settings()
    logical_target = trash_dir / "postprocess" / relative
    fast_result = try_unraid_postprocess_fast_move(
        source=source,
        logical_target=logical_target,
        root=output_root,
        relative=relative,
        kind="output",
        trash_relative=Path("postprocess") / relative,
    )
    if fast_result:
        return fast_result
    store = Storage(data_dir, trash_dir, media_dirs)
    result = store.move_to_trash([MoveRequest(source=source)])[0]
    if result.status == "moved":
        return move_result_payload(result)
    target = logical_target
    if target.exists():
        raise RuntimeError(f"托管版本回收目标已存在: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    return {"source": str(source), "target": str(target), "status": "moved", "reason": "managed output fallback", "mode": "managed"}


def move_postprocess_source_to_trash(task: dict[str, Any], product_path: str, settings_payload: dict[str, Any]) -> dict[str, Any] | None:
    source_value = str(task.get("input_path") or "").strip()
    if not source_value:
        return None
    source = Path(source_value)
    product = Path(str(product_path or ""))
    if not source:
        return None
    try:
        if product and source.resolve() == product.resolve():
            return None
    except OSError:
        return None
    download_root = Path(str(settings_payload.get("download_dir") or DEFAULT_POSTPROCESS_DOWNLOAD_DIR))
    if not path_under(source, download_root):
        raise RuntimeError("源文件不在后处理下载目录内，拒绝自动清理")
    if not source.exists() or not source.is_file():
        return {"source": str(source), "status": "skipped", "reason": "源文件不存在，可能已被清理"}

    media_dirs, trash_dir, data_dir = settings()
    relative = source.resolve().relative_to(download_root.resolve())
    logical_target = trash_dir / "postprocess" / "source" / relative
    fast_result = try_unraid_postprocess_fast_move(
        source=source,
        logical_target=logical_target,
        root=download_root,
        relative=relative,
        kind="download",
        trash_relative=Path("postprocess") / "source" / relative,
    )
    if fast_result:
        return fast_result
    store = Storage(data_dir, trash_dir, media_dirs)
    result = store.move_to_trash([MoveRequest(source=source)])[0]
    if result.status == "moved":
        return move_result_payload(result)

    target = logical_target
    if target.exists():
        raise RuntimeError(f"源文件回收目标已存在: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    return {"source": str(source), "target": str(target), "status": "moved", "reason": "postprocess source fallback", "mode": "managed"}


@dataclass(frozen=True)
class MediaProducts:
    services: ControllerServices

    def avoid_output_conflict(self, path: str, task_id: str) -> str:
        target = Path(path)
        if not self.output_path_conflicts(str(target), task_id):
            return str(target)
        suffix = "".join(target.suffixes) or target.suffix
        stem = target.name[: -len(suffix)] if suffix and target.name.endswith(suffix) else target.stem
        token = str(task_id or uuid.uuid4().hex)[:8]
        candidate = target.with_name(f"{stem}.{token}{suffix}")
        if self.output_path_conflicts(str(candidate), task_id):
            candidate = target.with_name(f"{stem}.{uuid.uuid4().hex}{suffix}")
        return str(candidate)

    def output_path_conflicts(self, path: str, task_id: str = "") -> bool:
        if not path:
            return False
        target_norm = normalize_media_path(path)
        if Path(path).exists():
            return True
        try:
            post = self.services.postprocess()
        except Exception:
            return False
        # A missing file may just be temporarily invisible on a share. Do not
        # publish a different attempt into an independent review record.
        if post.product_path_reserved(path):
            return True
        for task in post.list_tasks(limit=500):
            if task_id and str(task.get("id") or "") == task_id:
                continue
            existing = str(task.get("output_path") or "")
            if existing and normalize_media_path(existing) == target_norm:
                if str(task.get("status") or "") in {"failed", "ignored", "expired", "conflict"} and not Path(existing).exists():
                    continue
                return True
        for version in post.list_versions(limit=500):
            existing = str(version.get("path") or "")
            if existing and normalize_media_path(existing) == target_norm:
                if str(version.get("status") or "") in {"failed", "trashed"} and not Path(existing).exists():
                    continue
                return True
        return False

    def ensure_managed_original_product(self, task: dict[str, Any], settings_payload: dict[str, Any], source_path: str) -> str:
        source = Path(source_path)
        output_root = Path(str(settings_payload.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
        configured_output = str(task.get("output_path") or "").strip()
        if configured_output:
            target = Path(configured_output)
            try:
                if target.resolve() == source.resolve():
                    target = Path(build_postprocess_original_output_path(task, settings_payload, str(source)))
            except OSError:
                target = Path(build_postprocess_original_output_path(task, settings_payload, str(source)))
        else:
            target = Path(build_postprocess_original_output_path(task, settings_payload, str(source)))
        if not path_under(target, output_root):
            target = Path(build_postprocess_original_output_path(task, settings_payload, str(source)))
        target = Path(self.avoid_output_conflict(str(target), str(task.get("id") or "")))
        target.parent.mkdir(parents=True, exist_ok=True)
        with SpaceReservation(source.stat().st_size) as reservation:
            check_space(target, settings()[2], reservation=reservation)
            shutil.copy2(source, target)
        return str(target)

    def record_postprocess_metadata_sidecars(
        self, task_id: str, task: dict[str, Any], product_path: str, *, keep_source: bool,
    ) -> dict[str, Any]:
        post = self.services.postprocess()
        try:
            payload = sync_postprocess_metadata_sidecars(task, product_path, keep_source=keep_source)
            post.update_task(task_id, data={"metadata_sidecars": payload})
            post.add_event(
                task_id,
                "info",
                "metadata_sidecars_copied" if keep_source else "metadata_sidecars_moved",
                "刮削元数据同步检查完成，保留做种源" if keep_source else "刮削元数据已移动到转码目录",
                payload,
            )
            return payload
        except Exception as exc:
            payload = {"status": "failed", "error": str(exc), "output_path": product_path}
            post.update_task(task_id, data={"metadata_sidecars": payload})
            post.add_event(
                task_id,
                "error",
                "metadata_sidecars_failed",
                "刮削元数据同步失败，视频成品继续进入后处理链路",
                payload,
            )
            return payload

    def subtitle_artifact_candidates(self, worker_result: dict[str, Any] | None) -> list[Path]:
        job = subtitle_job_from_worker_result(worker_result)
        paths: list[Path] = []
        for key in SUBTITLE_FILE_KINDS:
            value = str(job.get(key) or "").strip()
            if value:
                paths.append(Path(rewrite_backend_path_to_console(value) or value))
        return paths

    def cleanup_postprocess_subtitle_artifacts(
        self,
        product_path: str,
        worker_result: dict[str, Any] | None,
        keep_paths: list[str],
    ) -> dict[str, Any]:
        product = Path(product_path)
        try:
            product_dir = product.parent.resolve()
        except OSError:
            product_dir = product.parent
        keep: set[str] = set()
        for item in keep_paths:
            if not item:
                continue
            try:
                keep.add(str(Path(item).resolve()))
            except OSError:
                keep.add(str(Path(item)))
        candidates: list[Path] = []
        candidates.extend(self.subtitle_artifact_candidates(worker_result))
        candidates.extend(product.parent.glob(f"{product.stem}.zh-CN.*"))
        candidates.extend(product.parent.glob(f"{product.stem}.zh.*"))
        candidates.extend(product.parent.glob(f"{product.stem}.bilingual.*"))
        unique_candidates = list(dict.fromkeys(candidates))
        cleanup_results: list[dict[str, object]] = []
        media_dirs, trash_dir, data_dir = settings()
        store = Storage(data_dir, trash_dir, media_dirs)
        for candidate in unique_candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            if str(resolved) in keep:
                continue
            if not resolved.exists() or not resolved.is_file():
                continue
            try:
                if resolved.parent.resolve() != product_dir:
                    continue
            except OSError:
                continue
            result = store.move_to_trash([MoveRequest(source=resolved)])[0]
            cleanup_results.append(move_result_payload(result))
        return {"checked": len(unique_candidates), "moved": cleanup_results}
