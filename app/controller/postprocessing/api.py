"""Postprocessing operations, retries, callbacks and task settings."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ...shared.access import api_credentials
from ...shared.runtime import frontend_api_token
from ...shared.compute_protocol import negotiate, valid_version
from ...shared.ffmpeg import build_ffmpeg_preview, normalize_transcode_settings_payload
from ...shared.jobs import job_payload
from ..dependencies import ComputeGateway, ControllerServices
from ..path_mapping import rewrite_subtitle_payload
from ..postprocess_service import WorkerCapacityFull, automation_since, task_in_automation_window
from ..subscriptions.library import SubscriptionLibrary
from ..subscriptions import trial, resident
from ..subscriptions.wash import WashRequests
from ..subtitle_cache import subtitle_job_from_result
from ..worker_binding import binding, matches_node, matches_receipt
from ..worker_results import (
    accepts_transcode_result, cancel_review_attempt, finish_task_stop, guarded_activation,
    postprocess_task_is_terminal, request_task_stop, same_execution_mode, transcode_attempt, worker_failure_code, worker_online, worker_snapshot,
)
from . import history_review, repairs, storage
from .queue import TaskQueue, effective_postprocess_worker_limit


def guard_standard_settings(payload):
    if resident.production():
        required = dict(target_codec="av1", auto_transcode_enabled=True, auto_subtitle_enabled=True,
                        download_dir="/media/moviemuse/downloads", output_dir="/media/moviemuse/processing/transcode")
        if any(k in payload and payload[k] != v for k, v in required.items()):
            raise HTTPException(409, "标准库使用固定路径、AV1 转码和自动字幕。可在订阅页暂停自动订阅。")
    if resident.enabled() and any(payload.get(k) for k in
                                  ("worker_auto_run", "external_qb_adopt_enabled", "external_qb_trash_source_enabled")):
        raise HTTPException(409, "标准库独立派发，保留做种源。请关闭旧队列自动派发、外部接管和源文件回收。")


def postprocess_subtitle_retry_job_id(task: dict[str, Any]) -> str:
    data = task.get("data") if isinstance(task.get("data"), dict) else {}
    subtitle_failure = data.get("subtitle_failure") if isinstance(data.get("subtitle_failure"), dict) else {}
    subtitle_status = data.get("subtitle_status") if isinstance(data.get("subtitle_status"), dict) else {}
    worker_result = data.get("worker_result") if isinstance(data.get("worker_result"), dict) else {}
    worker_job = worker_result.get("subtitle_job") if isinstance(worker_result.get("subtitle_job"), dict) else {}
    return str(
        data.get("subtitle_retry_source_job_id")
        or subtitle_failure.get("subtitle_job_id")
        or data.get("subtitle_job_id")
        or subtitle_status.get("id")
        or worker_job.get("id")
        or ""
    )


@dataclass(frozen=True)
class PostprocessAPI:
    services: ControllerServices
    compute: ComputeGateway
    api_run_postprocess_task: Callable[[str], dict[str, object]]
    download_av_from_mteam: Callable[..., dict[str, Any]]
    subscription_library: SubscriptionLibrary
    task_queue: TaskQueue
    validate_and_activate_postprocess_task: Callable[..., dict[str, Any]]
    wash_requests: WashRequests

    def api_storage_report(self) -> dict[str, Any]:
        report = storage.storage_report(self.services.postprocess(), self.compute)
        if resident.enabled():
            report["standard_maintenance"] = True
        return report

    def api_storage_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        return storage.storage_action(self.services.postprocess(), self.compute, payload)

    def api_history_review(self, payload: dict[str, Any]) -> dict[str, Any]:
        return history_review.request(self.services.postprocess(), self.compute, payload)

    def api_postprocess_tasks(self, status: str | None = None, limit: int = 200) -> dict[str, object]:
        statuses = [item.strip() for item in str(status or "").split(",") if item.strip()]
        post = self.services.postprocess()
        worker_status = self.compute.status()
        tasks = post.list_tasks(statuses=statuses or None, limit=limit)
        qb_rows = post.list_qb_torrents(limit=500)
        return {
            "tasks": tasks,
            "qb_torrents": qb_rows,
            "settings": post.get_settings(),
            "worker_status": worker_status,
            "recovered_finished": [],
        }

    def api_postprocess_task_events(self, task_id: str, limit: int = 200) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        return {"task": task, "events": post.list_events(task_id, limit=limit)}

    def api_recognize_subtitles(self, task_id: str) -> dict[str, object]:
        task = self.services.postprocess().get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if (task["status"] != "completed" or not repairs.needs_recognition(task)
                or not repairs.RETRYABLE_ERRORS.intersection(task["error_code"].split(";"))):
            raise HTTPException(status_code=409, detail="当前任务无需重新识别，请刷新后核对")
        return self.retry_completed_postprocess_subtitle(task, recognition=True)

    def retry_completed_postprocess_subtitle(self, task: dict[str, Any], *, recognition=False, queued=False) -> dict[str, object]:
        """Submit a repair or a claimed subtitle-only task without re-activating the video."""
        post = self.services.postprocess()
        task_id = str(task.get("id") or "")
        source_job_id = postprocess_subtitle_retry_job_id(task)
        if not source_job_id and not recognition:
            raise HTTPException(status_code=409, detail="已完成任务缺少原字幕任务 ID，无法只重试翻译")
        remote = bool(self.compute.backend_url())
        status = {}
        if remote:
            # Older workers ignore unknown retry fields and can overwrite the live subtitle.
            status = self.compute.status()
            negotiate(status, "isolated_subtitle_repair")
            if not status.get("online") or status.get("compute_enabled") is False:
                raise HTTPException(status_code=503, detail="算力端暂不可用，请恢复连接后重试")
            if not status.get("protocol_version") and not status.get("isolated_subtitle_repair"):
                raise HTTPException(status_code=409, detail="算力端不支持隔离字幕补做，请先更新算力端")
        if not matches_node(task, self.compute, status, subtitle=True):
            raise HTTPException(status_code=409, detail="字幕补做需要连接原接收端")
        defaults = self.compute.subtitle_defaults()
        translate_backend = str(defaults["translate_backend"])
        if recognition and (not defaults.get("translate") or not Path(task["output_path"]).is_file()):
            raise HTTPException(status_code=409, detail="请先确认成品视频存在并开启中文翻译")
        try:
            attempt = repairs.begin_repair(post, task, source_job_id, effective_postprocess_worker_limit(post.get_settings(), status),
                                           owner=binding(self.compute.backend_url(), status, subtitle=True), queued=queued)
        except WorkerCapacityFull as exc:
            raise HTTPException(status_code=409, detail="算力端并发已满，字幕补做未提交，请稍后重试") from exc
        try:
            if recognition:
                video = Path(attempt["output_path"])
                base = Path(post.get_settings()["output_dir"]) if task["data"].get("queue_subtitle_target") else video.parent
                directory = base / ".moviemuse-repairs" / attempt["data"]["subtitle_repair_attempt"]
                payload = {**defaults, "video_path": str(video), "output_dir": str(directory)}
                if remote:
                    result = self.compute.post("/api/subtitle/jobs", {
                        **rewrite_subtitle_payload(payload), "worker_id": status.get("worker_id"),
                    })
                else:
                    result = job_payload(self.compute.subtitles().create_job(**payload))
            elif remote:
                result = self.compute.post(f"/api/subtitle/jobs/{source_job_id}/retry", {
                    "translate_backend": translate_backend, "subtitle_repair_only": True,
                    **({"worker_id": status["worker_id"]} if status.get("worker_id") else {}),
                })
            else:
                try:
                    retried = self.compute.subtitles().retry_job(
                        source_job_id, translate_backend=translate_backend, subtitle_repair_only=True,
                    )
                except FileNotFoundError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                result = {"status": "ok", "job": job_payload(retried)}
            retry_job = subtitle_job_from_result(result) or {}
            retry_job_id = str(retry_job.get("id") or retry_job.get("job_id") or "")
            if not retry_job_id or retry_job_id == source_job_id:
                raise HTTPException(status_code=502, detail="算力端没有返回新的字幕任务 ID")
        except Exception as exc:
            repairs.finish_repair(post, attempt, "subtitle_failed", str(getattr(exc, "detail", exc)))
            raise
        updated = repairs.bind_job(post, attempt, retry_job, recognition=recognition)
        if not updated:
            repairs.finish_repair(post, attempt, "subtitle_version_changed", "字幕派发期间视频版本已变化")
            repairs.cancel_worker_job(post, self.compute, task_id, retry_job_id)
            raise HTTPException(status_code=409, detail="字幕派发期间任务或视频版本已变化")
        message = "原文字幕不可用，已单独重新识别并翻译" if recognition else "已复用原文字幕，仅重新执行翻译"
        if queued:
            message = "已复用库中视频，仅提交字幕识别和翻译"
        post.add_event(task_id, "info", "subtitle_retry", message, {
            "source_job_id": source_job_id,
            "retry_job_id": retry_job_id,
            "translate_backend": translate_backend,
        })
        try:
            resident.resume_subtitle_repair(task, updated)
        except (KeyError, ValueError, OSError, RuntimeError):
            # The repair is already bound. A journal I/O problem must not cause another POST.
            post.add_event(task_id, "warning", "subtitle_review_required",
                           "补做已派发，标准库记录暂不可用，完成后请单独复查")
        return {"status": "subtitle_processing", "task": updated, "subtitle_job": retry_job, "translation_only": not recognition}

    def api_retry_postprocess_task(self, task_id: str) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if task["status"] in {"archived", "paused"}:
            raise HTTPException(409, detail="请先恢复该任务")
        if task["status"] != "completed" and not task_in_automation_window(
            task, automation_since(post.get_settings())
        ):
            raise HTTPException(status_code=409, detail="旧任务已暂停，请勿重复派发")
        if repairs.repair_in_progress(task):
            raise HTTPException(status_code=409, detail="字幕补做正在进行中")
        if task["status"] == "completed":
            if trial.retry_publication(task, self.services):
                return {"status": "rechecking", "task": task}
            codes = set(str(task.get("error_code") or "").split(";"))
            if codes & repairs.RETRYABLE_ERRORS:
                return self.retry_completed_postprocess_subtitle(task)
            if repairs.is_repair_task(task) or "subtitle_version_changed" in codes:
                raise HTTPException(status_code=409, detail="该字幕补做已结束或视频版本已变化")
            raise HTTPException(status_code=409, detail="任务已完成，无需重试")
        if not postprocess_task_is_terminal(task):
            raise HTTPException(status_code=409, detail="任务已在队列中或正在执行，请刷新后查看")
        if task_id in post.dispatch_conflicts(retry_id=task_id):
            return {"status": "skipped", "reason": "same_av_conflict", "task": task}
        trial_state = trial.worker_retry(task, self.services, self.compute)
        acquisition_errors = {"download_push_failed", "mteam_missing_id", "mteam_not_found"}
        if (
            str(task.get("task_type") or "") == "subscription"
            and str(task.get("error_code") or "") in acquisition_errors
            and not str(task.get("torrent_hash") or "").strip()
            and not str(task.get("input_path") or "").strip()
        ):
            av_id = str(task.get("av_id") or "")
            av = next((item for item in self.services.subscriptions().get_subscribed_av() if str(item.get("id") or "") == av_id), None)
            if not av:
                raise HTTPException(status_code=404, detail="订阅番号不存在，无法重新获取 MTeam 资源")
            if not post.claim_task_status(task_id, {task["status"]}, "mteam_searching"):
                raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
            post.add_event(task_id, "info", "task_retry_acquisition", "用户手动重试 MTeam 获取和 qB 推送", {
                "previous_status": task.get("status", ""),
                "previous_error_code": task.get("error_code", ""),
            })
            result = self.download_av_from_mteam(av, post_task=post.get_task(task_id) or task)
            updated = post.get_task(task_id)
            if updated:
                self.subscription_library.sync_subscription_task_state(updated)
            return {"status": result.get("status", "error"), "task": updated, "download_result": result}
        next_status = self.task_queue.reset_postprocess_task_for_retry(task)
        updated = post.get_task(task_id)
        if not next_status or not updated:
            raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
        post.add_event(task_id, "info", "task_retry", "用户手动重试后处理任务", {
            "previous_status": task.get("status", ""),
            "next_status": next_status,
        })
        if trial_state and next_status == "ready_to_run":
            # The single-trial monitor is the only dispatcher for this retry.
            trial.update(trial_state, "processing", message="使用原下载副本重试转码")
            return {"status": next_status, "task": updated}
        if next_status == "ready_to_run" and str(updated.get("input_path") or "").strip():
            dispatched = self.api_run_postprocess_task(task_id)
            return {"status": dispatched.get("status", next_status), "task": post.get_task(task_id), "dispatch": dispatched}
        return {"status": next_status, "task": updated}

    def api_cancel_postprocess_task(self, task_id: str) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if repairs.repair_in_progress(task):
            result = repairs.finish_repair(post, task, "subtitle_cancelled", "用户取消了字幕补做，视频成品保持不变")
            if result["status"] == "ignored":
                raise HTTPException(status_code=409, detail="字幕任务状态已变化，请刷新后重试")
            job_id = task["data"].get("subtitle_job_id")
            if job_id:
                result["worker_cancel_confirmed"] = repairs.cancel_worker_job(post, self.compute, task_id, job_id)
            return result
        if task.get("status") == "completed":
            raise HTTPException(status_code=400, detail="已完成任务不能取消")
        if task["status"] in {"transcoding", "sent_to_worker"} and not transcode_attempt(task):
            raise HTTPException(status_code=409, detail="缺少转码任务 ID，无法确认终止，已保留记录")
        updated = request_task_stop(post, self.compute, task)
        if updated["status"] == "cancel_pending":
            return {"status": "cancel_pending", "worker_cancel_confirmed": False, "task": updated,
                    "message": updated["error_message"]}
        torrent_hash = str(task.get("torrent_hash") or "")
        if torrent_hash:
            post.update_qb_torrent(torrent_hash, status="ignored")
        self.wash_requests.sync_wash_status_for_postprocess_task(task, "cancelled", "用户手动取消后处理任务")
        post.add_event(task_id, "info", "task_cancelled", "用户手动取消后处理任务", {"previous_status": task.get("status", "")})
        return {"status": updated["status"], "task": updated, "worker_cancel_confirmed": True}

    def api_confirm_transcode_stopped(self, task_id: str, payload: dict[str, Any]) -> dict[str, object]:
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        attempt = cancel_review_attempt(task)
        if (not attempt or payload.get("job_id") != attempt or payload.get("confirmed") is not True
                or not same_execution_mode(task, self.compute)):
            raise HTTPException(status_code=409, detail="请核对此次转码，刷新后确认")
        status = self.compute.status()
        if not matches_node(task, self.compute, status):
            raise HTTPException(status_code=409, detail="请连接派发任务的原接收端")
        if not worker_online(status):
            raise HTTPException(status_code=409, detail="算力端离线，无法核对当前执行清单")
        jobs, complete = worker_snapshot(self.compute, status)
        if not complete or any((job.get("id") or job.get("job_id")) == attempt for job in jobs):
            raise HTTPException(status_code=409, detail="执行清单不完整或任务仍存在，请重试取消")
        updated = finish_task_stop(post, task, "manual")
        if updated["status"] == "ignored" and updated["error_code"] == "user_cancelled":
            if task.get("torrent_hash"):
                post.update_qb_torrent(task["torrent_hash"], status="ignored")
            self.wash_requests.sync_wash_status_for_postprocess_task(task, "cancelled", "用户确认转码已停止")
        return {"status": updated["status"], "task": updated, "confirmation": "manual", "job_id": attempt}

    def api_delete_postprocess_task(self, task_id: str) -> dict[str, object]:
        if any(j.get("task") == task_id for j in resident.active()):
            raise HTTPException(409, "标准库仍在处理此任务，已保留记录")
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if not postprocess_task_is_terminal(task):
            raise HTTPException(status_code=400, detail="运行中或排队中的后处理任务不能删除，请先取消或等待结束")
        deleted = post.delete_task(task_id)
        if not deleted:
            raise HTTPException(status_code=409, detail="任务状态已变化，未删除记录")
        return {"status": "ok", "deleted": deleted}

    def require_worker_callback(self, task_id: str, request: Request) -> None:
        # New dispatches use an attempt-specific credential. Older workers received
        # the configured controller token. A browser session never authorizes a callback.
        credentials = api_credentials(request)
        if not any(credentials):
            raise HTTPException(status_code=401, detail="缺少接收端回调凭据")
        task = self.services.postprocess().get_task(task_id)
        data = (task or {}).get("data") or {}
        expected = data.get("callback_token_hash")
        if "callback_token_hash" not in data:
            legacy = frontend_api_token()
            expected = hashlib.sha256(legacy.encode()).hexdigest() if legacy else ""
        if not expected or not any(secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)
                                   for token in credentials if token):
            raise HTTPException(status_code=401, detail="接收端回调凭据无效")

    async def api_postprocess_worker_done(self, task_id: str, request: Request) -> dict[str, object]:
        payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        if not isinstance(payload, dict):
            payload = {}
        if not valid_version(payload):
            return {"status": "ignored", "reason": "incompatible_protocol"}
        status = str(payload.get("status") or "worker_done").lower()
        post = self.services.postprocess()
        task = post.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="后处理任务不存在")
        if repairs.repair_in_progress(task):
            # These callbacks belong to the original video job. Subtitle results are polled by ID.
            return {"status": "ignored", "reason": "subtitle_repair_only", "task": task}
        if postprocess_task_is_terminal(task):
            post.add_event(task_id, "info", "worker_callback_ignored", "算力端回调到达时任务已终止，忽略回调", {
                "current_status": task.get("status", ""),
                "worker_payload": payload,
            })
            return {"status": "ignored", "message": "任务已终止，忽略 worker 回调", "task": task}
        failed = status in {"failed", "error", "cancelled", "canceled"}
        if not failed and status not in {"worker_done", "done", "completed", "success", "succeeded"}:
            return {"status": "ignored", "reason": "not_terminal"}
        subtitle_id = (task.get("data") or {}).get("subtitle_job_id")
        subtitle_failure = task["status"] == "subtitle_processing" and failed and subtitle_id and payload.get("job_id") == subtitle_id
        if subtitle_failure and not matches_receipt(task, payload, subtitle=True):
            return {"status": "ignored", "reason": "stale_worker_result"}
        if not subtitle_failure and not accepts_transcode_result(task, payload):
            return {"status": "ignored", "reason": "stale_worker_result"}
        message = str(payload.get("error") or payload.get("message") or "算力端任务失败")
        terminal_failure = failed and not subtitle_failure
        claimed = post.update_task(
            task_id, expected_status=task["status"], expected_updated_at=task["updated_at"],
            status="failed" if terminal_failure else "worker_done",
            error_code=worker_failure_code(payload) if terminal_failure else "",
            error_message=message if terminal_failure else "", data={} if subtitle_failure else {"worker_done": payload},
        )
        if not claimed:
            return {"status": "ignored", "reason": "status_changed"}
        if subtitle_failure:
            post.add_event(task_id, "error", "worker_done", "字幕算力端回报失败，继续保留并激活视频成品", payload)
            return await run_in_threadpool(
                guarded_activation,
                post, self.validate_and_activate_postprocess_task, task_id, output_path=str(task.get("output_path") or payload.get("output_path") or payload.get("video_path") or ""),
                subtitle_error={"error_code": "subtitle_failed", "message": message, "worker_payload": payload},
                worker_result=payload,
            )
        if failed:
            post.add_event(task_id, "error", "worker_done", "算力端回报失败", payload)
            return {"status": "failed", "message": message}
        post.add_event(task_id, "info", "worker_done", "算力端回报完成，开始 Unraid 校验", payload)
        worker_payload = (task.get("data") or {}).get("worker_payload") if isinstance(task.get("data"), dict) else {}
        if not isinstance(worker_payload, dict):
            worker_payload = {}
        return await run_in_threadpool(
            guarded_activation,
            self.services.postprocess(), self.validate_and_activate_postprocess_task, task_id,
            output_path=str(payload.get("console_output_path") or worker_payload.get("console_output_path") or payload.get("output_path") or payload.get("video_path") or ""),
            subtitle_path=str(payload.get("subtitle_path") or payload.get("srt_path") or ""),
            worker_result=payload,
        )

    async def api_validate_postprocess_task(self, task_id: str, request: Request) -> dict[str, object]:
        payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        if not isinstance(payload, dict):
            payload = {}
        task = self.services.postprocess().get_task(task_id)
        if task and (transcode_attempt(task) or task["data"].get("worker_done")):
            raise HTTPException(status_code=409, detail="已派发的转码仅可通过本次执行回执验收，请在文件管理中只读核对")
        return await run_in_threadpool(
            guarded_activation,
            self.services.postprocess(), self.validate_and_activate_postprocess_task, task_id,
            output_path=str(payload.get("output_path") or ""),
            subtitle_path=str(payload.get("subtitle_path") or ""),
            worker_result=payload,
        )

    def api_postprocess_versions(self, av_id: str | None = None, limit: int = 100) -> dict[str, object]:
        return {"versions": self.services.postprocess().list_versions(av_id, limit=limit)}

    def api_postprocess_settings(self) -> dict[str, object]:
        return {"settings": self.services.postprocess().get_settings(), "standard": resident.production()}

    async def api_update_postprocess_settings(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="设置内容必须是对象")
        if "target_codec" in payload or "target_encoder" in payload:
            payload = normalize_transcode_settings_payload(payload)
        guard_standard_settings(payload)
        settings_payload = self.services.postprocess().update_settings(payload)
        self.services.log("info", "postprocess", "后处理设置已保存", {
            "stage": "postprocess_settings_saved",
            "auto_transcode_enabled": settings_payload.get("auto_transcode_enabled"),
            "auto_subtitle_enabled": settings_payload.get("auto_subtitle_enabled"),
            "target_codec": settings_payload.get("target_codec"),
        })
        return {"settings": settings_payload}

    async def api_apply_postprocess_ffmpeg_settings(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="FFmpeg 设置内容必须是对象")
        payload = normalize_transcode_settings_payload(payload)
        guard_standard_settings(payload)
        settings_payload = self.services.postprocess().update_settings(payload)
        ffmpeg_payload = {
            "target_codec": settings_payload.get("target_codec"),
            "target_encoder": settings_payload.get("target_encoder"),
            "crf": settings_payload.get("crf"),
            "preset": settings_payload.get("preset"),
            "preset_flag": settings_payload.get("preset_flag"),
            "ffmpeg_mode": settings_payload.get("ffmpeg_mode"),
            "ffmpeg_standard_enabled": settings_payload.get("ffmpeg_standard_enabled"),
            "ffmpeg_custom_enabled": settings_payload.get("ffmpeg_custom_enabled"),
            "ffmpeg_custom_template": settings_payload.get("ffmpeg_custom_template"),
            "ffmpeg_standard_command": build_ffmpeg_preview(settings_payload),
        }
        remote_result: dict[str, Any] | None = None
        warning = ""
        if self.compute.backend_url():
            try:
                remote_result = self.compute.post("/api/transcode/settings", ffmpeg_payload, timeout=30)
            except HTTPException as exc:
                warning = f"FFmpeg 设置已保存到控制台，但暂时无法同步算力端: {exc.detail}"
        self.services.log("info", "postprocess", "FFmpeg 设置已应用", {
            "stage": "ffmpeg_settings_applied",
            "target_codec": settings_payload.get("target_codec"),
            "preset": settings_payload.get("preset"),
            "ffmpeg_custom_enabled": settings_payload.get("ffmpeg_custom_enabled"),
            "synced": bool(remote_result),
        })
        return {
            "status": "ok",
            "settings": settings_payload,
            "ffmpeg": ffmpeg_payload,
            "remote": remote_result,
            "warning": warning,
        }

    def api_run_postprocess_queue(self) -> dict[str, object]:
        if resident.production():
            raise HTTPException(409, "标准库由调度器派发。历史任务请逐项选择。")
        return self.task_queue.run_postprocess_queue()

    def run_manual(self, task_id: str) -> dict[str, object]:
        self.check_manual([task_id])
        return self.api_run_postprocess_task(task_id)

    def check_manual(self, ids):
        if resident.production() and set(ids).intersection(job.get("task") for job in resident.jobs()):
            raise HTTPException(409, "标准库任务请从订阅页复查，避免跳过下载和回执校验")

    async def api_run_selected_postprocess_tasks(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求内容必须是对象")
        task_ids = payload.get("task_ids")
        if not isinstance(task_ids, list):
            raise HTTPException(status_code=400, detail="task_ids 必须是数组")
        ids = [str(item) for item in task_ids if str(item or "").strip()]
        self.check_manual(ids)
        return self.task_queue.run_selected_postprocess_tasks(ids)

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/postprocess/storage", self.api_storage_report, methods=["GET"])
        app.add_api_route("/api/postprocess/storage", self.api_storage_action, methods=["POST"])
        app.add_api_route("/api/postprocess/storage/history", self.api_history_review, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks", self.api_postprocess_tasks, methods=["GET"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/events", self.api_postprocess_task_events, methods=["GET"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/run", self.run_manual, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/retry", self.api_retry_postprocess_task, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/recognize-subtitles", self.api_recognize_subtitles, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/cancel", self.api_cancel_postprocess_task, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/{task_id}/confirm-stopped", self.api_confirm_transcode_stopped, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/{task_id}", self.api_delete_postprocess_task, methods=["DELETE"])
        app.add_api_route(
            "/api/postprocess/tasks/{task_id}/worker-done", self.api_postprocess_worker_done,
            methods=["POST"], dependencies=[Depends(self.require_worker_callback)],
        )
        app.add_api_route("/api/postprocess/tasks/{task_id}/validate", self.api_validate_postprocess_task, methods=["POST"])
        app.add_api_route("/api/postprocess/versions", self.api_postprocess_versions, methods=["GET"])
        app.add_api_route("/api/postprocess/settings", self.api_postprocess_settings, methods=["GET"])
        app.add_api_route("/api/postprocess/settings", self.api_update_postprocess_settings, methods=["POST"])
        app.add_api_route("/api/postprocess/ffmpeg-settings/apply", self.api_apply_postprocess_ffmpeg_settings, methods=["POST"])
        app.add_api_route("/api/postprocess/queue/run", self.api_run_postprocess_queue, methods=["POST"])
        app.add_api_route("/api/postprocess/tasks/run-selected", self.api_run_selected_postprocess_tasks, methods=["POST"])
