"""Integration checks for slot ownership, cancellation and exception recovery."""

import asyncio
import os
import time
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing.api import PostprocessAPI
from app.controller.postprocessing.dispatch import TaskDispatch
from app.controller.postprocessing.media import MediaProducts
from app.controller.postprocessing.queue import TaskQueue
from app.controller.postprocessing.recovery import TaskRecovery
from app.controller.worker_results import apply_local_result, track_local_step
from app.shared import transcode


class ExecutionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.post = PostprocessService(self.root)
        self.post.update_settings({"max_concurrency": 3, "auto_transcode_enabled": True})
        self.services = Mock()
        self.services.postprocess.return_value = self.post
        self.worker = Mock()
        self.worker.backend_url.return_value = "http://worker.test"
        self.worker.get_safe.return_value = (None, "unavailable")
        self.worker.status.return_value = {"online": True, "effective_config": {"safe_limits": {"transcode": 1}}}
        self.dispatch = Mock(return_value={"status": "sent_to_worker"})
        self.validate = Mock(side_effect=RuntimeError("validator interrupted"))
        self.queue = TaskQueue(self.services, self.worker, lambda: self.recovery.active_postprocess_worker_count(),
                               self.dispatch, Mock(return_value=[]), Mock(return_value=[]))
        self.recovery = TaskRecovery(self.services, self.worker, Mock(), Mock(), Mock(), self.queue, self.validate, Mock())
        self.api = PostprocessAPI(self.services, self.worker, self.queue.api_run_postprocess_task,
                                  Mock(), Mock(), self.queue, self.validate, Mock())

    def task(self, status="ready_to_run", *, av_id="sample", **data):
        task = self.post.create_task(av_id=av_id, task_type="subscription", status=status, data=data)
        self.post.update_task(task["id"], input_path=str(self.root / "in.mkv"))
        return task["id"]

    def callback(self, task_id, job_id="j"):
        request = Mock(headers={"content-type": "application/json"},
                       json=AsyncMock(return_value={"job_id": job_id, "status": "worker_done"}))
        return asyncio.run(self.api.api_postprocess_worker_done(task_id, request))

    def test_interrupted_attempt_releases_slot_and_retry_avoids_existing_file(self):
        task_id = self.task("sent_to_worker", worker_job_id="first")
        output = self.root / "existing.mkv"
        output.write_bytes(b"unconfirmed")
        self.post.update_task(task_id, output_path=str(output))
        receipt = {"id": "first", "task_id": task_id, "status": "failed", "error_code": "worker_interrupted",
                   "temporary_path": "unfinished.part", "finished_at": 1, "error": "接收端重启"}
        self.recovery.sync_worker({"online": True, "transcode_jobs": {"items": [receipt], "total": 1}})
        failed = self.post.get_task(task_id)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "worker_interrupted")
        self.assertEqual(failed["data"]["worker_result"]["temporary_path"], "unfinished.part")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.worker.backend_url.return_value = ""
        self.worker.create_transcode.return_value = {"id": "second", "status": "queued"}
        self.post.update_task(task_id, status="dispatching")
        dispatch = TaskDispatch(self.services, self.worker, MediaProducts(self.services), self.validate)
        dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        next_path = self.worker.create_transcode.call_args.args[0]["output_path"]
        self.assertNotEqual(Path(next_path), output)
        self.assertEqual(self.post.get_task(task_id)["output_path"], next_path)
        self.assertEqual(output.read_bytes(), b"unconfirmed")

    def test_full_worker_blocks_single_run_retry_selected_and_automatic_queue(self):
        self.task("transcoding", worker_job_id="previous")
        first, retry = self.task(av_id="first"), self.task("failed", av_id="retry")
        self.assertEqual(self.queue.api_run_postprocess_task(first).get("reason"), "concurrency_full")
        self.assertEqual(self.api.api_retry_postprocess_task(retry)["dispatch"]["reason"], "concurrency_full")
        self.assertEqual(self.queue.run_selected_postprocess_tasks([first])["queued"], 1)
        self.assertEqual(self.queue.run_postprocess_queue()["queued"], 2)
        self.dispatch.assert_not_called()
        self.assertEqual(self.post.get_task(retry)["status"], "ready_to_run")

    def test_two_simultaneous_requests_cannot_claim_last_slot_twice(self):
        barrier = threading.Barrier(2)
        status = self.worker.status.return_value
        self.worker.status.side_effect = lambda: (barrier.wait(timeout=5), status)[1]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(self.queue.api_run_postprocess_task, [self.task(), self.task(av_id="other")]))
        self.assertEqual(self.dispatch.call_count, 1)
        self.assertEqual(sum(item.get("reason") == "concurrency_full" for item in results), 1)

    def test_cancel_requires_matching_worker_confirmation_before_delete(self):
        task_id = self.task("transcoding", worker_job_id="j")
        self.worker.post.side_effect = HTTPException(status_code=502, detail="offline")
        result = self.api.api_cancel_postprocess_task(task_id)
        self.assertEqual(result["status"], "cancel_pending")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        with self.assertRaises(HTTPException):
            self.api.api_delete_postprocess_task(task_id)
        self.assertEqual(self.callback(task_id)["status"], "ignored")
        self.validate.assert_not_called()
        self.worker.post.side_effect = None
        self.worker.post.return_value = {"job_id": "other", "status": "cancelled", "task_id": task_id}
        self.assertEqual(self.api.api_cancel_postprocess_task(task_id)["status"], "cancel_pending")
        self.worker.post.return_value = {"job_id": "j", "status": "cancelled", "task_id": task_id}
        self.assertEqual(self.api.api_cancel_postprocess_task(task_id)["status"], "ignored")
        self.assertEqual(self.worker.post.call_args.args, ("/api/transcode/jobs/j/cancel", {"task_id": task_id}))
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.assertEqual(self.api.api_delete_postprocess_task(task_id)["status"], "ok")

    def test_callback_exception_releases_slot_and_does_not_auto_resubmit(self):
        task_id = self.task("sent_to_worker", worker_job_id="j")
        result = self.callback(task_id)
        self.assertEqual(result["status"], "failed")
        self.assertIn("validator interrupted", self.post.get_task(task_id)["error_message"])
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.assertEqual(self.callback(task_id)["status"], "ignored")
        self.queue.run_postprocess_queue()
        self.dispatch.assert_not_called()

    def test_offline_cancel_is_retried_after_reconnection_even_if_paused(self):
        task_id = self.task("sent_to_worker", worker_job_id="j")
        self.worker.post.side_effect = TimeoutError()
        self.api.api_cancel_postprocess_task(task_id)
        self.recovery.sync_worker({"online": False})
        self.worker.post.assert_called_once()
        self.worker.post.side_effect = None
        self.worker.post.return_value = {"job_id": "j", "task_id": task_id, "status": "cancelled"}
        self.recovery.sync_worker({"online": True, "compute_enabled": False})
        self.assertEqual(self.worker.post.call_count, 2)
        self.assertEqual(self.post.get_task(task_id)["status"], "ignored")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)

    def missing_cancel(self):
        self.enterContext(patch.dict(os.environ, POSTPROCESS_CANCEL_MISSING_GRACE_SECONDS="60"))
        task_id = self.task("sent_to_worker", worker_job_id="missing", worker_remote=True)
        self.worker.post.side_effect = HTTPException(status_code=404, detail="unknown job")
        self.api.api_cancel_postprocess_task(task_id)
        self.empty = {"online": True, "transcode_jobs": {"total": 0, "items": []}}
        self.worker.status.return_value = self.empty
        self.base_time = time.time()
        self.sync_at(0)
        return task_id

    def sync_at(self, seconds, status=None):
        with patch("time.time", return_value=self.base_time + seconds):
            self.recovery.sync_worker(status or self.empty)

    def test_permanent_404_releases_only_capacity_and_requires_matching_manual_confirmation(self):
        task_id = self.missing_cancel()
        self.sync_at(59)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        self.sync_at(61)
        self.sync_at(86400)
        task = self.post.get_task(task_id)
        self.assertEqual(task["status"], "cancel_pending")
        self.assertEqual(task["error_code"], "worker_cancel_review")
        self.assertFalse(task["data"]["worker_cancel_confirmed"])
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        with self.assertRaises(HTTPException):
            self.api.api_delete_postprocess_task(task_id)
        self.assertEqual(self.queue.api_run_postprocess_task(self.task(av_id="other"))["status"], "sent_to_worker")
        self.assertEqual(self.callback(task_id, "missing")["status"], "ignored")
        for payload in [{"job_id": "old", "confirmed": True}, {"job_id": "missing", "confirmed": False}]:
            with self.assertRaises(HTTPException):
                self.api.api_confirm_transcode_stopped(task_id, payload)
        confirm = {"job_id": "missing", "confirmed": True}
        self.worker.status.return_value = {"online": False}
        with self.assertRaises(HTTPException):
            self.api.api_confirm_transcode_stopped(task_id, confirm)
        self.worker.status.return_value = self.empty
        result = self.api.api_confirm_transcode_stopped(task_id, confirm)
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(result["task"]["data"]["cancel_confirmation"], "manual")

    def test_cancel_absence_resets_on_disconnect_incomplete_list_and_live_process(self):
        task_id = self.missing_cancel()
        self.sync_at(70, {"online": False})
        self.sync_at(80)
        self.sync_at(150, {"online": True, "transcode_jobs": {"items": [], "total": 2}})
        self.sync_at(160)
        self.sync_at(230, {"online": True, "transcode_jobs": {"items": [], "total": 0, "process_job_ids": ["missing"]}})
        self.sync_at(240)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        self.sync_at(305)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        job = {"id": "missing", "task_id": task_id, "status": "running"}
        live = {"online": True, "transcode_jobs": {"items": [job], "total": 1}}
        self.worker.status.return_value = live
        with self.assertRaises(HTTPException):
            self.api.api_confirm_transcode_stopped(task_id, {"job_id": "missing", "confirmed": True})
        self.sync_at(315, live)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        job.update(status="failed", task_id="other")
        self.sync_at(400, live)
        self.assertEqual(self.post.get_task(task_id)["status"], "cancel_pending")
        job.update(task_id=task_id)
        self.sync_at(420, live)
        self.assertEqual(self.post.get_task(task_id)["status"], "ignored")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)

    def test_manual_retry_without_polling_uses_two_complete_snapshots(self):
        task_id = self.task("transcoding", worker_job_id="j", worker_remote=True)
        self.worker.status.return_value = {"online": True, "transcode_jobs": {"total": 0, "items": []}}
        self.worker.post.side_effect = HTTPException(status_code=405, detail="unsupported")
        with patch.dict(os.environ, POSTPROCESS_CANCEL_MISSING_GRACE_SECONDS="60"):
            self.api.api_cancel_postprocess_task(task_id)
            self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
            with patch("time.time", return_value=time.time() + 65):
                self.api.api_cancel_postprocess_task(task_id)
            self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.worker.backend_url.return_value = ""
        with self.assertRaises(HTTPException):
            self.api.api_confirm_transcode_stopped(task_id, {"job_id": "j", "confirmed": True})

    def test_timeout_and_empty_snapshot_never_imply_stopped(self):
        task_id = self.missing_cancel()
        self.worker.post.side_effect = TimeoutError()
        self.sync_at(100)
        self.sync_at(86400)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        self.assertEqual(self.post.get_task(task_id)["status"], "cancel_pending")

    def test_local_result_exception_does_not_block_next_task(self):
        task_id = self.task("transcoding", worker_job_id="j")
        apply_local_result(self.post, task_id, {"job_id": "j", "status": "worker_done"}, self.validate)
        self.assertEqual(self.post.get_task(task_id)["status"], "failed")
        self.queue.api_run_postprocess_task(self.task())
        self.dispatch.assert_called_once()

    def test_old_dispatch_failure_cannot_roll_back_another_attempt(self):
        task_id = self.task()
        def retry_before_error(task):
            self.post.update_task(task_id, status="sent_to_worker",
                                  data={"dispatch_attempt": "replacement", "worker_job_id": "next"})
            raise TimeoutError("late response")
        self.dispatch.side_effect = retry_before_error
        self.assertEqual(self.queue.api_run_postprocess_task(task_id)["status"], "skipped")
        self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_job_id"], "next")

    def test_cancel_without_exit_confirmation_never_marks_worker_stopped(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = transcode.subprocess.TimeoutExpired("ffmpeg", 3)
        job = {"id": "j", "task_id": "t", "status": "running"}
        with patch.dict(transcode.transcode_jobs, {"j": job}), patch.dict(transcode._transcode_processes, {"j": process}):
            with self.assertRaises(HTTPException) as raised:
                transcode.cancel_transcode_job("j", "t")
            self.assertEqual(raised.exception.status_code, 503)
            process.terminate.assert_called_once()
            process.kill.assert_called_once()
            self.assertEqual(job["status"], "cancelling")
            self.assertIs(transcode._transcode_processes["j"], process)

    def test_exception_after_activation_preserves_active_version(self):
        task_id = self.task("transcoding", worker_job_id="j")
        def fail_refresh(*args, **kwargs):
            self.post.add_version(av_id="sample", path=str(self.root / "out.mp4"), source_type="transcode",
                                  status="active", metadata={"task_id": task_id})
            self.post.update_task(task_id, status="jellyfin_refreshing")
            raise RuntimeError("refresh failed")
        self.validate.side_effect = fail_refresh
        self.assertEqual(self.callback(task_id)["status"], "completed")
        self.assertEqual(self.post.get_task(task_id)["error_code"], "recovery_check_required")
        self.assertEqual(self.post.active_version("sample")["metadata"]["task_id"], task_id)
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)

    def test_old_exception_does_not_overwrite_replacement_attempt(self):
        task_id = self.task("transcoding", worker_job_id="j", dispatch_attempt="old")
        def swap(*args, **kwargs):
            self.post.update_task(task_id, status="transcode_validating",
                                  data={"dispatch_attempt": "new", "worker_job_id": "next"})
            raise RuntimeError("late")
        self.validate.side_effect = swap
        self.assertEqual(self.callback(task_id)["status"], "ignored")
        self.assertEqual(self.post.get_task(task_id)["status"], "transcode_validating")

    def test_watchdog_releases_orphans_but_not_live_validation(self):
        with patch("time.time", return_value=1000):
            orphan_ids = [self.task(state) for state in ["dispatching", "worker_done", "transcode_validating",
                          "version_validating", "transcode_done", "subtitle_validating", "jellyfin_refreshing"]]
            live = self.task("transcode_validating")
        with track_local_step(live):
            self.recovery.maintain_worker()
        self.assertEqual(self.post.get_task(live)["status"], "transcode_validating")
        for task_id in orphan_ids:
            self.assertEqual(self.post.get_task(task_id)["status"], "failed")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        self.dispatch.assert_not_called()

    def test_running_worker_does_not_block_local_only_processing(self):
        self.task("transcoding", worker_job_id="j")
        self.post.update_settings({"auto_transcode_enabled": False, "auto_subtitle_enabled": False})
        self.dispatch.return_value = {"status": "completed"}
        self.assertEqual(self.queue.api_run_postprocess_task(self.task(av_id="other"))["status"], "completed")
        self.worker.status.assert_not_called()
