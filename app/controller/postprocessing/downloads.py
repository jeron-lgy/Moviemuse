"""Adopt eligible torrents, resolve local files and guard protected downloads."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..catalog import av_id_parts, canonical_av_id
from ..dependencies import ControllerServices
from ..media_paths import VIDEO_EXTENSIONS, normalize_media_path, normalized_media_path_is_under
from ..path_mapping import rewrite_proxy_path
from ..postprocess_service import automation_since, in_automation_window
from ..scanner import detect_catalog_number
from .dispatch import TaskDispatch
from .qbittorrent import TorrentClient, qb_torrent_files


QB_DONE_STATES = {"completed", "uploading", "stalledUP", "pausedUP", "stoppedUP", "forcedUP", "queuedUP"}


def qb_tags_text(value: Any) -> str:
    if isinstance(value, list):
        return ",".join(str(part).strip() for part in value if str(part).strip())
    return str(value or "").strip()


def qb_tag_set(value: Any) -> set[str]:
    return {item.strip().lower() for item in qb_tags_text(value).split(",") if item.strip()}


def qb_torrent_hash(item: dict[str, Any]) -> str:
    for key in ("hash", "infohash_v1", "infohash_v2"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def infer_external_qb_av_id(item: dict[str, Any], files: list[dict[str, Any]] | None = None) -> str:
    candidates = [
        item.get("name", ""),
        item.get("content_path", ""),
        item.get("save_path", ""),
    ]
    for file_item in files or []:
        candidates.append(file_item.get("name", ""))
    for candidate in candidates:
        detected = detect_catalog_number(str(candidate or ""))
        if detected:
            return canonical_av_id(detected)
    return ""


def external_qb_adoption_match(item: dict[str, Any], post_settings: dict[str, Any]) -> dict[str, Any]:
    since = automation_since(post_settings)
    if not in_automation_window(item.get("added_on"), since):
        return {"ok": False, "reason": "旧下载或没有可核对的添加时间"}
    if since:
        root = normalize_media_path(str(post_settings.get("download_dir") or ""))
        folder = normalize_media_path(str(item.get("save_path") or ""))
        if not root or not folder or not normalized_media_path_is_under(folder, root):
            return {"ok": False, "reason": "下载不在当前接管目录内"}
    category = str(item.get("category") or "").strip()
    tags = qb_tag_set(item.get("tags", ""))
    allowed_categories = {str(item).strip().lower() for item in post_settings.get("allowed_categories") or [] if str(item).strip()}
    required_tags = {str(item).strip().lower() for item in post_settings.get("required_tags") or [] if str(item).strip()}
    if not allowed_categories and not required_tags:
        return {"ok": False, "reason": "未配置 qB 接管分类或标签，拒绝扫描外部种子"}
    if allowed_categories and category.lower() not in allowed_categories:
        return {"ok": False, "reason": f"qB 分类 {category} 不在接管范围", "category": category}
    missing_tags = sorted(required_tags - tags)
    if missing_tags:
        return {"ok": False, "reason": f"qB 标签缺失: {', '.join(missing_tags)}", "tags": sorted(tags)}
    return {"ok": True, "category": category, "tags": sorted(tags)}


def resolve_qb_file_path(content_path: str, file_name: str) -> str:
    name_path = Path(file_name)
    if name_path.is_absolute():
        return file_name.replace("\\", "/")
    content = Path(content_path)
    if content.suffix.lower() in VIDEO_EXTENSIONS:
        if not file_name or name_path.name.lower() == content.name.lower():
            return content_path.replace("\\", "/")
        return str(content.parent / file_name).replace("\\", "/")
    parts = name_path.parts
    if parts and parts[0].lower() == content.name.lower():
        return str(content.parent / file_name).replace("\\", "/")
    return (str(content / file_name) if content_path else file_name).replace("\\", "/")


def catalog_ids_match(expected: str, candidate: str) -> bool:
    expected_prefix, expected_number = av_id_parts(expected)
    candidate_prefix, candidate_number = av_id_parts(candidate)
    if not expected_prefix or not candidate_prefix:
        return False
    return (
        expected_prefix == candidate_prefix
        and (expected_number.lstrip("0") or "0") == (candidate_number.lstrip("0") or "0")
    )


def pick_main_video_file(files: list[dict[str, Any]], av_id: str, content_path: str) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    normalized_av_id = canonical_av_id(av_id)
    av_lower = normalized_av_id.lower()
    for item in files:
        name = str(item.get("name") or "")
        suffix = Path(name).suffix.lower()
        lower = name.lower()
        if suffix not in VIDEO_EXTENSIONS:
            continue
        if any(token in lower for token in ("sample", "trailer")):
            continue
        if normalized_av_id:
            detected = canonical_av_id(detect_catalog_number(name))
            if detected:
                if not catalog_ids_match(normalized_av_id, detected):
                    continue
            elif av_lower not in lower:
                continue
        size = int(item.get("size") or 0)
        full_path = resolve_qb_file_path(content_path, name)
        candidates.append({"path": full_path, "name": name, "size": size, "reason": "matched_av_largest_video"})
    if candidates:
        return sorted(candidates, key=lambda row: row["size"], reverse=True)[0]
    content = Path(content_path)
    detected_content = canonical_av_id(detect_catalog_number(content.name))
    if content.suffix.lower() in VIDEO_EXTENSIONS and (
        catalog_ids_match(normalized_av_id, detected_content) or (av_lower and av_lower in content.name.lower())
    ):
        return {"path": content_path, "name": content.name, "size": 0, "reason": "content_path_video"}
    return None


def local_postprocess_path_candidates(path: str) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    raw = str(path or "").strip()
    if not raw:
        return candidates
    rewritten = rewrite_proxy_path(raw)
    for label, value in (("mapped_path", rewritten), ("path", raw)):
        if not value:
            continue
        candidate = Path(str(value))
        if any(existing == candidate for _, existing in candidates):
            continue
        candidates.append((label, candidate))
    return candidates


def local_postprocess_file_ready(path: str, expected_size: int = 0) -> dict[str, Any]:
    candidates = local_postprocess_path_candidates(path)
    target = next((candidate for _, candidate in candidates if candidate.exists() and candidate.is_file()), None)
    if target is None:
        checked = [{label: str(candidate)} for label, candidate in candidates]
        return {
            "ok": False,
            "reason": "控制端无法读取下载文件，请检查 qB 下载目录和路径映射",
            "path": str(path or ""),
            "checked_paths": checked,
        }
    first = target.stat().st_size
    time.sleep(0.2)
    second = target.stat().st_size
    if first <= 0 or first != second:
        return {
            "ok": False,
            "reason": "下载文件本地大小未稳定",
            "path": str(target),
            "size_before": first,
            "size_after": second,
        }
    if expected_size > 0:
        tolerance = max(1024 * 1024, int(expected_size * 0.02))
        delta = abs(second - expected_size)
        if delta > tolerance:
            return {
                "ok": False,
                "reason": "下载文件本地大小与 qB 记录差异过大",
                "path": str(target),
                "file_size": second,
                "expected_size": expected_size,
                "size_delta": delta,
                "size_tolerance": tolerance,
            }
    return {"ok": True, "path": str(target), "file_size": second, "expected_size": expected_size}


@dataclass(frozen=True)
class DownloadMonitor:
    services: ControllerServices
    task_dispatch: TaskDispatch
    torrent_client: TorrentClient

    def adopt_external_qb_torrents(self, qb_config: dict[str, Any]) -> dict[str, Any]:
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            return {"status": "disabled", "adopted": 0}
        base_url = str(qb_config.get("url") or "").strip().rstrip("/")
        if not base_url:
            return {"status": "skipped", "reason": "未配置 qBittorrent Web UI 地址", "adopted": 0}
        post = self.services.postprocess()
        post_settings = post.get_settings()
        if not bool(post_settings.get("external_qb_adopt_enabled")):
            return {"status": "disabled", "adopted": 0}

        def operation(client: httpx.Client, _auth_method: str) -> dict[str, Any]:
            response = client.get(f"{base_url}/api/v2/torrents/info")
            response.raise_for_status()
            items = response.json()
            if not isinstance(items, list):
                items = []
            adopted: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                torrent_hash = qb_torrent_hash(raw_item)
                name = str(raw_item.get("name") or "")
                if not torrent_hash:
                    skipped.append({"name": name, "reason": "missing_hash"})
                    continue
                if post.get_qb_torrent(torrent_hash):
                    skipped.append({"torrent_hash": torrent_hash, "name": name, "reason": "already_bound"})
                    continue
                match = external_qb_adoption_match(raw_item, post_settings)
                if not match.get("ok"):
                    skipped.append({"torrent_hash": torrent_hash, "name": name, "reason": match.get("reason", "")})
                    continue
                files: list[dict[str, Any]] = []
                av_id = infer_external_qb_av_id(raw_item)
                if not av_id:
                    files = qb_torrent_files(client, base_url, torrent_hash)
                    av_id = infer_external_qb_av_id(raw_item, files)
                if not av_id:
                    skipped.append({"torrent_hash": torrent_hash, "name": name, "reason": "missing_av_id"})
                    continue
                category = str(raw_item.get("category") or "")
                tags = qb_tags_text(raw_item.get("tags", ""))
                save_path = str(raw_item.get("save_path") or "")
                content_path = str(raw_item.get("content_path") or save_path)
                progress = float(raw_item.get("progress") or 0)
                state = str(raw_item.get("state") or "")
                size = int(raw_item.get("size") or raw_item.get("total_size") or 0)
                task = post.create_task(
                    av_id=av_id,
                    task_type="external_qb",
                    status="torrent_pushed",
                    target_codec=str(post_settings.get("target_codec") or "av1"),
                    needs_subtitle=bool(post_settings.get("auto_subtitle_enabled")),
                    data={
                        "source": "external_qb",
                        "qb_name": name,
                        "external_qb_hash": torrent_hash,
                        "source_cleanup": "keep",
                        "files_preview": files[:20],
                    },
                )
                post.bind_qb_torrent(
                    task_id=task["id"],
                    av_id=av_id,
                    torrent_hash=torrent_hash,
                    category=category,
                    tags=tags,
                    save_path=save_path,
                    status="torrent_pushed",
                    data={
                        "source": "external_qb",
                        "qb_name": name,
                        "content_path": content_path,
                        "progress": progress,
                        "state": state,
                        "size": size,
                    },
                )
                post.update_qb_torrent(
                    torrent_hash,
                    category=category,
                    tags=tags,
                    save_path=save_path,
                    content_path=content_path,
                    progress=progress,
                    state=state,
                    data={"source": "external_qb", "qb_name": name},
                )
                post.add_event(task["id"], "info", "external_qb_adopted", "外部 qB 种子已接管到后处理队列", {
                    "torrent_hash": torrent_hash,
                    "av_id": av_id,
                    "category": category,
                    "tags": tags,
                    "save_path": save_path,
                    "content_path": content_path,
                    "source_cleanup": "keep",
                })
                adopted.append({"task_id": task["id"], "av_id": av_id, "torrent_hash": torrent_hash, "name": name})
            return {"status": "ok", "checked": len(items), "adopted": len(adopted), "items": adopted, "skipped": skipped[:20]}

        return self.torrent_client.with_qbittorrent_client(base_url, qb_config, operation, timeout=30)

    def poll_qb_postprocess_once(self) -> dict[str, Any]:
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            return {"checked": 0, "adoption": {"status": "disabled", "adopted": 0}, "results": []}
        post = self.services.postprocess()
        settings_data = self.services.system_settings().get()
        qb_config = settings_data.get("qbittorrent", {})
        adoption: dict[str, Any] = {"status": "disabled", "adopted": 0}
        if bool(post.get_settings().get("external_qb_adopt_enabled")):
            try:
                adoption = self.adopt_external_qb_torrents(qb_config)
            except Exception as exc:
                adoption = {"status": "error", "message": str(exc), "adopted": 0}
                self.services.log("error", "qbittorrent", "外部 qB 种子接管扫描失败", {
                    "stage": "external_qb_adopt_failed",
                    "error": str(exc),
                })
        pending = post.list_qb_torrents(statuses=["torrent_pushed", "downloading"], limit=200, automatic_only=True)
        results: list[dict[str, Any]] = []
        for row in pending:
            task = post.get_task(str(row.get("task_id") or ""))
            if not task:
                continue
            try:
                result = self.refresh_qb_torrent_status(row, task, qb_config)
                results.append(result)
            except Exception as exc:
                post.update_task(task["id"], status="failed", error_code="qb_poll_failed", error_message=str(exc))
                post.add_event(task["id"], "error", "qb_poll_failed", "qB 下载状态轮询失败", {"error": str(exc)})
                results.append({"torrent_hash": row.get("torrent_hash", ""), "status": "error", "message": str(exc)})
        return {"checked": len(pending), "adoption": adoption, "results": results}

    def refresh_qb_torrent_status(self, row: dict[str, Any], task: dict[str, Any], qb_config: dict[str, Any]) -> dict[str, Any]:
        base_url = str(qb_config.get("url") or "").strip().rstrip("/")
        if not base_url:
            raise RuntimeError("未配置 qBittorrent Web UI 地址")
        torrent_hash = str(row.get("torrent_hash") or "")
        post = self.services.postprocess()

        def operation(client: httpx.Client, _auth_method: str) -> dict[str, Any]:
            resp = client.get(f"{base_url}/api/v2/torrents/info", params={"hashes": torrent_hash})
            resp.raise_for_status()
            items = resp.json()
            if not items:
                post.update_qb_torrent(torrent_hash, status="missing")
                post.update_task(task["id"], status="failed", error_code="qb_torrent_missing", error_message="qB 中找不到系统绑定的种子")
                return {"torrent_hash": torrent_hash, "status": "missing"}
            item = items[0]
            progress = float(item.get("progress") or 0)
            state = str(item.get("state") or "")
            content_path = str(item.get("content_path") or item.get("save_path") or "")
            category = str(item.get("category") or row.get("category") or "")
            tags_value = item.get("tags", row.get("tags", ""))
            tags = ",".join(str(part).strip() for part in tags_value if str(part).strip()) if isinstance(tags_value, list) else str(tags_value or "")
            save_path = str(item.get("save_path") or row.get("save_path") or "")
            size = int(item.get("size") or item.get("total_size") or 0)
            complete = progress >= 1.0 and state in QB_DONE_STATES and bool(content_path)
            previous_size = int(row.get("size") or 0)
            stable = complete and size > 0 and previous_size == size
            post.update_qb_torrent(
                torrent_hash,
                category=category,
                tags=tags,
                save_path=save_path,
                content_path=content_path,
                progress=progress,
                state=state,
                size=size,
                status="downloaded" if stable else "downloading",
                completed_at=time.time() if stable else 0,
                data={"qb_name": item.get("name", ""), "save_path": save_path},
            )
            if not stable:
                post.update_task(task["id"], status="downloading", data={"qb_progress": progress, "qb_state": state, "content_path": content_path})
                return {"torrent_hash": torrent_hash, "status": "downloading", "progress": progress, "state": state}

            files = qb_torrent_files(client, base_url, torrent_hash)
            picked = pick_main_video_file(files, str(task.get("av_id") or ""), content_path)
            if not picked:
                post.update_qb_torrent(torrent_hash, status="file_pick_failed", data={"files": files[:20]})
                post.update_task(task["id"], status="failed", error_code="file_pick_failed", error_message="下载完成但未能选择主视频文件")
                post.add_event(task["id"], "error", "file_pick_failed", "下载完成但未能选择主视频文件", {"files": files[:20]})
                return {"torrent_hash": torrent_hash, "status": "file_pick_failed"}
            file_ready = local_postprocess_file_ready(str(picked.get("path") or ""), int(picked.get("size") or 0))
            if not file_ready.get("ok"):
                post.update_qb_torrent(torrent_hash, status="downloading")
                post.update_task(task["id"], status="downloading", data={"picked_video": picked, "file_ready": file_ready})
                post.add_event(task["id"], "info", "download_file_waiting", "qB 已完成，但控制端下载文件尚未就绪", {
                    "torrent_hash": torrent_hash,
                    "picked_video": picked,
                    "file_ready": file_ready,
                })
                return {"torrent_hash": torrent_hash, "status": "download_file_waiting", "file_ready": file_ready}
            effective_row = dict(row)
            effective_row.update({"category": category, "tags": tags, "save_path": save_path, "content_path": content_path})
            protection = self.qb_protection_check(effective_row, qb_config, content_path, str(picked.get("path") or ""))
            if not protection["ok"]:
                post.update_qb_torrent(torrent_hash, status="ignored", data={"protection": protection, "picked_video": picked})
                post.update_task(task["id"], status="ignored", error_code="protected_check_failed", error_message=protection["reason"], input_path=picked["path"])
                post.add_event(task["id"], "error", "protected_check_failed", "qB 保护规则未通过", protection)
                return {"torrent_hash": torrent_hash, "status": "ignored", "reason": protection["reason"]}
            post_settings = post.get_settings()
            needs_worker = bool(post_settings.get("auto_transcode_enabled") or post_settings.get("auto_subtitle_enabled"))
            next_status = "ready_to_run"
            if needs_worker:
                next_status = "waiting_worker" if self.task_dispatch.worker_is_offline() else "ready_to_run"
            post.update_task(task["id"], status=next_status, input_path=picked["path"], data={"picked_video": picked, "file_ready": file_ready, "protection": protection})
            post.add_event(task["id"], "info", "downloaded", "qB 下载完成，主视频已通过保护检查", {
                "torrent_hash": torrent_hash,
                "input_path": picked["path"],
                "next_status": next_status,
                "needs_worker": needs_worker,
                "file_ready": file_ready,
            })
            return {"torrent_hash": torrent_hash, "status": next_status, "input_path": picked["path"]}

        return self.torrent_client.with_qbittorrent_client(base_url, qb_config, operation, timeout=30)

    def qb_protection_check(self, row: dict[str, Any], qb_config: dict[str, Any], content_path: str, selected_path: str = "") -> dict[str, Any]:
        post_settings = self.services.postprocess().get_settings()
        category = str(row.get("category") or "")
        tags = {item.strip().lower() for item in str(row.get("tags") or "").split(",") if item.strip()}
        allowed_categories = {item.lower() for item in post_settings.get("allowed_categories") or []}
        required_tags = {item.lower() for item in post_settings.get("required_tags") or []}
        download_dir = normalize_media_path(str(post_settings.get("download_dir") or ""))
        save_path = normalize_media_path(str(row.get("save_path") or qb_config.get("save_path") or ""))
        content_norm = normalize_media_path(content_path)
        selected_norm = normalize_media_path(selected_path)
        if allowed_categories and category.lower() not in allowed_categories:
            return {"ok": False, "reason": f"qB 分类 {category} 不在允许列表", "category": category}
        missing_tags = sorted(required_tags - tags)
        if missing_tags:
            return {"ok": False, "reason": f"qB 标签缺失: {', '.join(missing_tags)}", "tags": sorted(tags)}
        if download_dir and not normalized_media_path_is_under(content_norm, download_dir):
            return {"ok": False, "reason": f"下载内容路径不在 {download_dir}", "save_path": save_path, "content_path": content_norm}
        if download_dir and selected_norm and not normalized_media_path_is_under(selected_norm, download_dir):
            return {
                "ok": False,
                "reason": f"选中视频路径不在 {download_dir}",
                "save_path": save_path,
                "content_path": content_norm,
                "selected_path": selected_norm,
            }
        if download_dir and save_path and not normalized_media_path_is_under(save_path, download_dir):
            return {"ok": False, "reason": f"下载目录不在 {download_dir}", "save_path": save_path, "content_path": content_norm}
        return {"ok": True, "category": category, "tags": sorted(tags), "save_path": save_path, "content_path": content_norm, "selected_path": selected_norm}
