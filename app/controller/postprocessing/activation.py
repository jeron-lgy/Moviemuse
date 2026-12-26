"""Validate products, activate media versions and finish subtitle repairs."""

from __future__ import annotations

import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from ..dependencies import ControllerServices
from ..jellyfin.library import refresh_subtitle_item
from ..worker_binding import matches_node
from ..worker_results import guarded_activation
from ..path_mapping import rewrite_backend_path_to_console
from ..postprocess_service import DEFAULT_POSTPROCESS_OUTPUT_DIR, queue_resume_time
from ..subscriptions.library import SubscriptionLibrary
from ..subscriptions import trial
from . import repairs
from .dispatch import TaskDispatch
from .identity import VerifiedOutput, require_review, verify_output
from .media import (
    MediaProducts,
    ensure_managed_subtitle_product,
    ensure_managed_vtt_product,
    move_managed_version_to_trash,
    move_postprocess_source_to_trash,
    path_under,
    pick_subtitle_output,
    validate_managed_version_trashable,
)


@dataclass(frozen=True)
class MediaActivation:
    services: ControllerServices
    media_products: MediaProducts
    refresh_jellyfin_library: Callable[[dict[str, Any]], dict[str, Any]]
    subscription_library: SubscriptionLibrary
    task_dispatch: TaskDispatch
    validate_subtitle_output: Callable[..., dict[str, Any]]
    validate_video_output: Callable[..., dict[str, Any]]

    def _refresh_product(self, number: str, video: str, *, subtitles: bool, sources_changed: bool) -> dict[str, Any]:
        config = self.services.system_settings().get().get("jellyfin", {})
        if subtitles and isinstance(config, dict):
            # The watcher can index temporary original-language tracks during translation.
            # A library scan may leave those stale indexes on an unchanged video file.
            item = refresh_subtitle_item(config, number, video, existing_only=True)
            if item["status"] == "ok" and not sources_changed:
                return item
        # The normal discovery pass is still required for new or removed videos.
        return self.refresh_jellyfin_library(config)

    def validate_and_activate_postprocess_task(
        self,
        task_id: str,
        *,
        output_path: str = "",
        subtitle_path: str = "",
        subtitle_error: dict[str, Any] | None = None,
        worker_result: dict[str, Any] | None = None,
        proof: VerifiedOutput | None = None,
    ) -> dict[str, Any]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if task.get("status") in {"ignored", "cancel_pending"}:
            return {"status": "ignored", "reason": "cancelled"}
        if repairs.repair_in_progress(task):
            return {"status": "ignored", "reason": "subtitle_repair_only"}
        settings_payload = post.get_settings()
        chosen_output = rewrite_backend_path_to_console(output_path or str(task.get("output_path") or "")) or ""
        subtitle_path = rewrite_backend_path_to_console(subtitle_path) or ""
        try:
            proof = proof or verify_output(task, chosen_output)
            if proof:
                proof.check(task, chosen_output)
        except (ValueError, OSError) as exc:
            return require_review(post, task, exc)

        def check_product(path: str, *, activated: bool = False) -> dict[str, Any] | None:
            if not proof:
                return None
            current = post.get_task(task_id)
            if (not current or current["status"] != "transcode_validating"
                    or current["data"].get("worker_job_id") != task["data"].get("worker_job_id")):
                return {"status": "ignored", "reason": "status_changed"}
            try:
                proof.check(current, path)
            except (ValueError, OSError) as exc:
                return require_review(post, current, exc, activated=activated)
            return None

        transcode = bool(proof or settings_payload.get("auto_transcode_enabled"))
        if worker_result and not transcode:
            post.update_task(task_id, data={"worker_result": worker_result})
        subtitle_failure = dict(subtitle_error or {})
        if subtitle_failure:
            post.add_event(task_id, "error", "subtitle_failed", "字幕阶段失败，继续保留并激活视频成品", subtitle_failure)
        task_data = task.get("data") if isinstance(task.get("data"), dict) else {}
        source_type = str(task.get("task_type") or "subscription")
        resumed = bool(queue_resume_time(task))
        keep_qb_source = resumed or (
            source_type == "external_qb" and not settings_payload.get("external_qb_trash_source_enabled")
        )
        metadata_sidecars = task_data.get("metadata_sidecars") if isinstance(task_data.get("metadata_sidecars"), dict) else {}
        if transcode:
            if not post.update_task(task_id, expected_status=task["status"], expected_updated_at=task["updated_at"],
                                    status="transcode_validating", output_path=chosen_output,
                                    data={"worker_result": worker_result} if worker_result else {}):
                return {"status": "ignored", "reason": "status_changed"}
            validation = self.validate_video_output(
                chosen_output,
                target_codec=str(task.get("target_codec") or settings_payload.get("target_codec") or ""),
                source_path=str(task.get("input_path") or ""),
            )
            post.add_event(task_id, "info" if validation.get("ok") else "error", "transcode_validating", "转码成品校验完成", validation)
            if problem := check_product(chosen_output):
                return problem
            if not validation.get("ok"):
                post.update_task(task_id, status="failed", error_code="transcode_validation_failed", error_message=str(validation.get("reason") or "转码校验失败"))
                return {"status": "failed", "validation": validation}
            product_path = str(validation.get("path") or chosen_output)
            if proof and Path(product_path) != proof.path:
                return require_review(post, post.get_task(task_id), ValueError("校验路径与派发记录不一致"))
            needs_job = (bool(settings_payload.get("auto_subtitle_enabled")) and bool(task.get("needs_subtitle"))
                         and not subtitle_path and not subtitle_failure)
            # A pause drains accepted jobs. Subtitle recognition is a separate Worker job.
            if (needs_job and proof and proof.attempt
                    and self.task_dispatch.compute.status().get("compute_enabled") is False):
                if problem := check_product(product_path):
                    return problem
                if not post.update_task(task_id, expected_status="transcode_validating", status="waiting_worker",
                                        output_path=product_path, error_code="", error_message="",
                                        data={"transcode_validation": validation, "pending_subtitle_for": proof.attempt}):
                    return {"status": "ignored", "reason": "status_changed"}
                post.add_event(task_id, "info", "subtitle_deferred", "转码校验通过，算力端恢复接单后继续字幕")
                return {"task_id": task_id, "status": "waiting_worker", "reason": "worker_paused"}
            if not subtitle_path and not task_data.get("instant_play"):
                metadata_sidecars = self.media_products.record_postprocess_metadata_sidecars(
                    task_id, task, product_path, keep_source=keep_qb_source,
                )
            if needs_job:
                if problem := check_product(product_path):
                    return problem
                if not post.update_task(task_id, expected_status="transcode_validating", status="transcode_done",
                                        output_path=product_path, data={"transcode_validation": validation,
                                                                        "pending_subtitle_for": "",
                                                                        "metadata_sidecars": metadata_sidecars}):
                    return {"status": "ignored", "reason": "status_changed"}
                post.add_event(task_id, "info", "transcode_done", "转码校验通过，继续派发字幕任务", {"output_path": product_path})
                return self.task_dispatch.submit_postprocess_subtitle_task({**task, "output_path": product_path}, product_path)
            has_chinese_subtitle = False
        else:
            input_source = str(task.get("input_path") or "")
            source_product = chosen_output or input_source
            if chosen_output and not Path(chosen_output).exists() and input_source and Path(input_source).exists():
                source_product = input_source
            output_root = Path(str(settings_payload.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
            if path_under(Path(source_product), output_root):
                product_path = source_product
            else:
                try:
                    product_path = self.media_products.ensure_managed_original_product(task, settings_payload, source_product)
                    post.update_task(task_id, output_path=product_path, data={"managed_original_source": source_product})
                    post.add_event(task_id, "info", "managed_original_created", "原始视频已复制到托管成品目录", {
                        "source_path": source_product,
                        "output_path": product_path,
                    })
                except Exception as exc:
                    post.update_task(task_id, status="failed", error_code="managed_original_failed", error_message=str(exc))
                    post.add_event(task_id, "error", "managed_original_failed", "原始视频复制到托管成品目录失败", {
                        "source_path": source_product,
                        "error": str(exc),
                    })
                    return {"status": "failed", "message": str(exc)}
            validation = self.validate_video_output(product_path, target_codec="", source_path=str(task.get("input_path") or ""))
            if not validation.get("ok"):
                post.update_task(task_id, status="failed", error_code="video_validation_failed", error_message=str(validation.get("reason") or "视频校验失败"))
                post.add_event(task_id, "error", "video_validation_failed", "视频成品校验失败", validation)
                return {"status": "failed", "validation": validation}
            has_chinese_subtitle = False
        subtitle_validation: dict[str, Any] | None = None
        if subtitle_path:
            subtitle_validation = self.validate_subtitle_output(subtitle_path, video_path=product_path)
            post.add_event(task_id, "info" if subtitle_validation.get("ok") else "error", "subtitle_validating", "字幕成品校验完成", subtitle_validation)
            has_chinese_subtitle = bool(subtitle_validation.get("ok"))
            if not subtitle_validation.get("ok") and bool(task.get("needs_subtitle")):
                subtitle_failure = {
                    "error_code": "subtitle_validation_failed",
                    "message": str(subtitle_validation.get("reason") or "字幕校验失败"),
                    "validation": subtitle_validation,
                }
                post.add_event(task_id, "error", "subtitle_validation_failed", "字幕校验失败，视频成品继续进入版本链", subtitle_failure)
            if subtitle_validation.get("ok"):
                managed_subtitle_path = ensure_managed_subtitle_product(subtitle_path, product_path)
                if managed_subtitle_path != subtitle_path:
                    subtitle_path = managed_subtitle_path
                    subtitle_validation = self.validate_subtitle_output(subtitle_path, video_path=product_path)
                    post.add_event(task_id, "info", "subtitle_managed", "中文字幕已复制到最终视频目录", subtitle_validation)
                managed_vtt_path = ensure_managed_vtt_product(worker_result, product_path)
                if managed_vtt_path:
                    post.add_event(task_id, "info", "subtitle_vtt_managed", "VTT 字幕已整理到最终视频目录", {"path": managed_vtt_path})
                cleanup_payload = self.media_products.cleanup_postprocess_subtitle_artifacts(
                    product_path,
                    worker_result,
                    [subtitle_path, managed_vtt_path],
                )
                if cleanup_payload.get("moved"):
                    post.add_event(task_id, "info", "subtitle_artifacts_cleaned", "字幕中间文件已移动到 trash", cleanup_payload)
        version_codec = (
            str(task.get("target_codec") or settings_payload.get("target_codec") or "")
            if transcode
            else str(validation.get("codec_name") or "")
        )
        if problem := check_product(product_path):
            return problem
        version = post.add_version(
            av_id=str(task.get("av_id") or ""),
            path=product_path,
            source_type=source_type,
            codec=version_codec,
            has_chinese_subtitle=has_chinese_subtitle,
            status="ready",
            generated_by="moviemuse",
            file_size=int(validation.get("file_size") or 0),
            mtime=float(validation.get("mtime") or 0),
            metadata={
                "task_id": task_id,
                "validation": validation,
                "output_sha256": (task_data.get("worker_done") or {}).get("output_sha256", ""),
                "subtitle_validation": subtitle_validation or {},
                "subtitle_failure": subtitle_failure,
                "metadata_sidecars": metadata_sidecars,
            },
        )
        if source_type == "standard_upgrade":
            # Do not enter the legacy supersede/trash path. Keep the old version
            # active until playback and subtitle proofs arrive for its successor.
            old = post.active_version(task["av_id"])
            upgrade = task_data.get("upgrade") or {}
            instant = task_data.get("instant_play") or {}
            if (not old or old["id"] != task["source_version_id"] or old["id"] != upgrade.get("version")
                    or not instant.get("owner") or not instant.get("upgrade") or instant["upgrade"] != upgrade.get("run")
                    or task.get("supersede_version_id") or not proof or not has_chinese_subtitle or subtitle_failure):
                post.update_version(version["id"],status="failed")
                post.update_task(task_id, status="failed", error_code="upgrade_unconfirmed",
                                 error_message="洗版回执或字幕不完整，保留旧版")
                return {"status":"failed","reason":"upgrade_unconfirmed"}
            if problem := check_product(product_path):
                post.update_version(version["id"],status="failed")
                return problem
            updated = post.update_task(task_id,expected_status="transcode_validating",status="completed",
                        output_path=product_path,error_code="",error_message="",
                        data=dict(version_id=version["id"],source_trash={"status":"skipped"},
                                  jellyfin_refresh={"status":"skipped"},activation={"status":"staged"}))
            if not updated:
                post.update_version(version["id"],status="failed")
                return {"status":"ignored","reason":"status_changed"}
            post.add_event(task_id,"info","upgrade_staged","新版和字幕已暂存，等待算力端验收。旧版继续播放")
            return {"status":"completed","version":version,"activation":{"status":"staged"}}
        trash_payload: dict[str, Any] | None = None
        old_version_trash_failure: dict[str, Any] | None = None
        supersede_version_id = str(task.get("supersede_version_id") or "")
        old_version: dict[str, Any] | None = None
        if supersede_version_id:
            old_version = post.get_version(supersede_version_id)
            if not old_version:
                post.update_task(task_id, status="conflict", error_code="supersede_missing", error_message="洗版绑定的旧版本不存在")
                post.update_version(version["id"], status="failed", metadata={"activation_conflict": {"status": "conflict", "message": "洗版绑定的旧版本不存在"}})
                return {"status": "conflict", "message": "洗版绑定的旧版本不存在"}
            current_active = post.active_version(str(task.get("av_id") or ""))
            if not current_active or str(current_active.get("id") or "") != supersede_version_id:
                message = "active version 已变化，拒绝移动旧版本"
                post.update_task(task_id, status="conflict", error_code="active_version_changed", error_message=message)
                post.update_version(version["id"], status="failed", metadata={
                    "activation_conflict": {
                        "status": "conflict",
                        "message": message,
                        "expected_active_version_id": supersede_version_id,
                        "current_active_version_id": (current_active or {}).get("id", ""),
                    }
                })
                post.add_event(task_id, "error", "old_version_trashing", message, {
                    "expected_active_version_id": supersede_version_id,
                    "current_active_version_id": (current_active or {}).get("id", ""),
                })
                return {"status": "conflict", "message": message}
            try:
                validate_managed_version_trashable(old_version, settings_payload)
            except Exception as exc:
                post.update_task(task_id, status="failed", error_code="old_version_trash_failed", error_message=str(exc))
                post.update_version(version["id"], status="failed", metadata={
                    "activation_conflict": {
                        "status": "failed",
                        "message": str(exc),
                        "error_code": "old_version_trash_failed",
                    }
                })
                post.add_event(task_id, "error", "old_version_trashing", "旧 active version 回收预检失败", {"error": str(exc), "version": old_version})
                return {"status": "failed", "message": str(exc), "version": version}
        if problem := check_product(product_path):
            post.update_version(version["id"], status="failed")
            return problem
        activation = post.activate_version(
            version["id"],
            supersede_version_id=supersede_version_id,
        )
        if activation.get("status") != "activated":
            post.update_version(version["id"], status="failed", metadata={"activation_conflict": activation})
            post.update_task(task_id, status="conflict", error_code="version_activate_conflict", error_message=str(activation.get("message") or "版本激活冲突"))
            post.add_event(task_id, "error", "version_activating", "版本激活失败", activation)
            return activation
        if supersede_version_id and old_version:
            if problem := check_product(product_path, activated=True):
                return problem
            try:
                trash_payload = move_managed_version_to_trash(old_version, settings_payload)
                post.update_version(
                    supersede_version_id,
                    status="trashed",
                    trashed_at=time.time(),
                    metadata={
                        "trashed_path": str((trash_payload or {}).get("target") or ""),
                        "trash_result": trash_payload,
                    },
                )
                post.add_event(task_id, "info", "old_version_trashing", "旧 active version 已移动到 trash", {
                    "version_id": supersede_version_id,
                    "trash": trash_payload,
                })
            except Exception as exc:
                old_version_trash_failure = {
                    "error_code": "old_version_trash_failed",
                    "message": str(exc),
                    "version_id": supersede_version_id,
                    "path": old_version.get("path", ""),
                }
                post.add_event(task_id, "error", "old_version_trashing", "旧 active version 移动到 trash 失败，新版本保持激活", old_version_trash_failure)
        source_trash_payload: dict[str, Any] | None = None
        source_trash_failure: dict[str, Any] | None = None
        if task_data.get("instant_play") or keep_qb_source:
            source_trash_payload = {
                "status": "skipped",
                "reason": "保留已恢复任务的下载源文件" if resumed else "保留下载源文件，避免影响做种",
                "input_path": task.get("input_path", ""),
            }
            post.add_event(task_id, "info", "source_trashing_skipped", "已跳过源文件清理，保留做种", source_trash_payload)
        else:
            if problem := check_product(product_path, activated=True):
                return problem
            try:
                source_trash_payload = move_postprocess_source_to_trash(task, product_path, settings_payload)
                if source_trash_payload:
                    post.add_event(task_id, "info", "source_trashing", "后处理源文件已移动到 trash", source_trash_payload)
            except Exception as exc:
                source_trash_failure = {
                    "error_code": "source_trash_failed",
                    "message": str(exc),
                    "input_path": task.get("input_path", ""),
                }
                source_trash_payload = {"status": "failed", **source_trash_failure}
                post.add_event(task_id, "error", "source_trashing", "后处理源文件移动到 trash 失败，版本保持激活", source_trash_failure)
        post.update_task(task_id, status="jellyfin_refreshing", output_path=product_path, error_code="", error_message="", data={"version_id": version["id"], "activation": activation})
        if task_data.get("instant_play"):
            jellyfin_refresh = {"status": "skipped", "message": "等待独立播放路径切换后单项刷新"}
        else:
            jellyfin_refresh = self._refresh_product(
                task["av_id"], product_path, subtitles=has_chinese_subtitle,
                sources_changed=bool(supersede_version_id) or not keep_qb_source,
            )
        post.add_event(
            task_id,
            "info" if jellyfin_refresh.get("status") in {"ok", "skipped"} else "error",
            "jellyfin_refreshing",
            "Jellyfin 媒体库刷新已处理",
            jellyfin_refresh,
        )
        completion_warnings = [warning for warning in (subtitle_failure, old_version_trash_failure, source_trash_failure) if warning]
        completion_error_code = ";".join(str(item.get("error_code") or "warning") for item in completion_warnings)
        completion_error_message = "；".join(str(item.get("message") or item.get("reason") or item.get("error_code") or "后处理告警") for item in completion_warnings)
        completion_message = "后处理任务已完成并激活版本，有告警" if completion_warnings else "后处理任务已完成并激活版本"
        post.update_task(
            task_id,
            status="completed",
            output_path=product_path,
            error_code=completion_error_code,
            error_message=completion_error_message,
            data={
                "jellyfin_refresh": jellyfin_refresh,
                "source_trash": source_trash_payload,
                "subtitle_failure": subtitle_failure,
                "old_version_trash_failure": old_version_trash_failure,
                "source_trash_failure": source_trash_failure,
                "metadata_sidecars": metadata_sidecars,
            },
        )
        post.add_event(task_id, "info", "completed", completion_message, {
            "version_id": version["id"],
            "output_path": product_path,
            "trash": trash_payload,
            "source_trash": source_trash_payload,
            "jellyfin_refresh": jellyfin_refresh,
            "subtitle_failure": subtitle_failure,
            "old_version_trash_failure": old_version_trash_failure,
            "source_trash_failure": source_trash_failure,
            "metadata_sidecars": metadata_sidecars,
        })
        if subtitle_failure and source_trash_failure:
            user_message = "后处理完成，字幕失败，源文件清理失败"
        elif subtitle_failure:
            user_message = "后处理完成，字幕失败"
        elif old_version_trash_failure:
            user_message = "后处理完成，旧版本清理失败"
        elif source_trash_failure:
            user_message = "后处理完成，源文件清理失败"
        else:
            user_message = "后处理完成"
        if source_type.startswith("wash_"):
            mode = "4k" if source_type == "wash_4k" else "chinese"
            updated_subscription = self.services.subscriptions().update_av_wash(str(task.get("av_id") or ""), {
                "mode": mode,
                "status": "completed",
                "download_status": "completed",
                "download_message": user_message if subtitle_failure else "洗版后处理完成",
                "new_path": product_path,
                "task_id": task_id,
            })
            if updated_subscription:
                self.subscription_library.notify_wash_completed(updated_subscription, task_id=task_id, path=product_path)
        elif source_type == "subscription" and not task_data.get("instant_play") and not trial.owns_staged_task(task):
            updated_subscription = self.services.subscriptions().update_av_download(str(task.get("av_id") or ""), {
                "download_status": "completed",
                "download_message": f"{user_message}，等待 Jellyfin 确认",
                "jellyfin_path": product_path,
                "downloaded_at": time.time(),
            })
            if updated_subscription:
                self.subscription_library.refresh_subscription_library_status(
                    updated_subscription,
                    include_existing=False,
                    transition_source="migration" if resumed else "postprocess",
                    notification_key=task_id,
                )
        if bool(task.get("needs_subtitle")) and not resumed:
            if subtitle_failure:
                self.services.notify("subtitle_failed", {
                    "status": "failed",
                    "title": f"字幕任务失败：{task.get('av_id') or task_id}",
                    "detail": str(subtitle_failure.get("message") or subtitle_failure.get("reason") or "字幕阶段失败"),
                    "av_id": task.get("av_id", ""),
                    "task_id": task_id,
                    "path": product_path,
                })
            elif has_chinese_subtitle:
                self.services.notify("subtitle_completed", {
                    "status": "completed",
                    "title": f"字幕任务完成：{task.get('av_id') or task_id}",
                    "detail": f"中文字幕已生成并通过校验：{subtitle_path}",
                    "av_id": task.get("av_id", ""),
                    "task_id": task_id,
                    "path": subtitle_path,
                })
        return {
            "status": "completed",
            "version": post.get_version(version["id"]),
            "activation": activation,
            "trash": trash_payload,
            "source_trash": source_trash_payload,
            "subtitle_failure": subtitle_failure,
            "old_version_trash_failure": old_version_trash_failure,
            "source_trash_failure": source_trash_failure,
        }

    def poll_subtitle_postprocess_once(self, worker_status: dict[str, Any] | None = None) -> dict[str, Any]:
        post = self.services.postprocess()
        tasks = post.list_tasks(statuses=["subtitle_processing"], limit=200)
        results: list[dict[str, Any]] = []
        for task in tasks:
            task_id = str(task.get("id") or "")
            job_id = str((task.get("data") or {}).get("subtitle_job_id") or "")
            device = task["data"].get("subtitle_worker_id")
            lookup = self.task_dispatch.subtitle_job_status
            if "subtitle_worker_remote" in task["data"] or device:
                compute = self.task_dispatch.compute
                if worker_status is None:
                    worker_status = compute.status()
                if not matches_node(task, compute, worker_status, subtitle=True):
                    results.append({"task_id": task_id, "status": "worker_changed"})
                    continue
                if device:
                    lookup = partial(lookup, device=device)
            if repairs.repair_in_progress(task):
                result = repairs.poll_repair(post, task, lookup, self.validate_subtitle_output)
                self._refresh_repaired_subtitle(result)
                results.append({"task_id": task_id, "status": result["status"], "subtitle_job_id": job_id, "translation_only": True})
                continue
            try:
                job = lookup(job_id) if job_id else None
                if job and str(job.get("id") or job.get("job_id") or "") != job_id:
                    raise ValueError("算力端返回的字幕任务 ID 不匹配")
            except Exception as exc:
                if isinstance(exc, FileNotFoundError) or (isinstance(exc, HTTPException) and exc.status_code == 404):
                    job = None
                else:
                    post.add_event_if_due(task_id, "warning", "subtitle_poll_failed", "字幕任务暂时无法查询",
                                          {"subtitle_job_id": job_id, "error": str(exc)}, min_interval_seconds=300, fingerprint=job_id)
                    results.append({"task_id": task_id, "status": "poll_error", "error": str(exc)})
                    continue
            status = str((job or {}).get("status") or "")
            if job and status not in {"completed", "failed", "cancelled", "canceled", "error"}:
                if task["data"].get("subtitle_status") != job:
                    post.update_task(task_id, expected_status="subtitle_processing", expected_updated_at=task["updated_at"],
                                     data={"subtitle_status": job})
                results.append({"task_id": task_id, "status": status or "unknown", "subtitle_job_id": job_id})
                continue
            # A cancellation, callback or another poll may have won while the HTTP request was pending.
            if not post.update_task(task_id, expected_status="subtitle_processing", expected_updated_at=task["updated_at"],
                                    status="subtitle_validating", data={"subtitle_status": job or {}, "worker_sync": {}}):
                results.append({"task_id": task_id, "status": "ignored", "reason": "status_changed"})
                continue
            subtitle_path = pick_subtitle_output(job) if status == "completed" else ""
            failure = None
            if not job_id:
                failure = {"error_code": "subtitle_job_missing", "message": "字幕阶段缺少 job_id"}
            elif not job:
                failure = {"error_code": "subtitle_job_not_found", "message": "算力端找不到字幕任务"}
            elif status in {"failed", "error", "cancelled", "canceled"}:
                failure = {"error_code": "subtitle_cancelled" if status in {"cancelled", "canceled"} else "subtitle_failed",
                           "message": str(job.get("error") or job.get("message") or "字幕任务未完成")}
            elif not subtitle_path:
                failure = {"error_code": "subtitle_output_missing", "message": "字幕任务完成但没有输出字幕路径"}
            if failure:
                failure.update(subtitle_job_id=job_id, job=job or {})
            result = guarded_activation(
                post, self.validate_and_activate_postprocess_task, task_id, output_path=str(task.get("output_path") or (job or {}).get("video_path") or ""),
                subtitle_path=subtitle_path, subtitle_error=failure, worker_result={"subtitle_job": job or {}},
            )
            item = {"task_id": task_id, "status": result.get("status", "completed"), "subtitle_job_id": job_id}
            if failure:
                item.update(reason=failure["error_code"], error=failure["message"])
            results.append(item)
        return {"checked": len(tasks), "results": results}

    def finish_postprocess_subtitle_repair(self, task: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
        result = repairs.complete_job(self.services.postprocess(), task, job, self.validate_subtitle_output)
        self._refresh_repaired_subtitle(result)
        return result

    def _refresh_repaired_subtitle(self, result: dict[str, Any]) -> None:
        task = result.get("task")
        if not task or not result.get("subtitle_path") or task["data"].get("instant_play"):
            return
        config = self.services.system_settings().get().get("jellyfin", {})
        if not isinstance(config, dict):
            return
        refresh = refresh_subtitle_item(config, task["av_id"], task["output_path"])
        if refresh["status"] != "skipped":
            self.services.postprocess().add_event(
                task["id"], "warning" if refresh["status"] == "error" else "info", "subtitle_item_refresh",
                "字幕已补做，Jellyfin 条目刷新失败" if refresh["status"] == "error" else "已通知 Jellyfin 重新读取字幕",
                refresh,
            )
