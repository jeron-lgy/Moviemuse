"""Controller restart, worker reconciliation and callback races without a running worker."""

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing.activation import MediaActivation
from app.controller.postprocessing.api import PostprocessAPI
from app.controller.postprocessing.dispatch import TaskDispatch
from app.controller.postprocessing.media import MediaProducts
from app.controller.postprocessing.queue import TaskQueue
from app.controller.postprocessing.recovery import TaskRecovery
from app.controller.worker_results import apply_local_result
from app.shared import transcode


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.root), MEDIA_DIRS=str(self.root),
                                     POSTPROCESS_WORKER_DONE_GRACE_SECONDS="0",
                                     POSTPROCESS_WORKER_MISSING_GRACE_SECONDS="60",
                                     POSTPROCESS_WORKER_STALL_SECONDS="120"))
        self.post = PostprocessService(self.root)
        self.services = Mock()
        self.services.postprocess.return_value = self.post
        self.compute = Mock()
        self.compute.backend_url.return_value = "http://worker.test"
        self.compute.status.return_value = self.snapshot()
        self.compute.get_safe.return_value = (None, "timeout")
        self.compute.callback_url.return_value = "http://controller.test/done"
        self.activate = Mock(return_value={"status": "completed"})
        self.dispatch = TaskDispatch(self.services, self.compute, MediaProducts(self.services), self.activate)
        self.activation = MediaActivation(self.services, Mock(), Mock(), Mock(), self.dispatch, Mock(), Mock())
        queue = TaskQueue(self.services, self.compute, Mock(), self.dispatch.dispatch_postprocess_task, Mock(), Mock())
        self.recovery = TaskRecovery(self.services, self.compute, Mock(), self.activation, Mock(), queue, self.activate, Mock())
        self.api = PostprocessAPI(self.services, self.compute, Mock(), Mock(), Mock(), Mock(), self.activate, Mock())
        self.output = self.root / "out.mp4"

    def task(self, status="sent_to_worker", **data):
        task = self.post.create_task(av_id="TEST-001", task_type="subscription", status=status, data=data)
        self.post.update_task(task["id"], input_path=str(self.root / "in.mp4"), output_path=str(self.output))
        return task["id"]

    @staticmethod
    def snapshot(*jobs):
        return {"online": True, "transcode_jobs": {"items": list(jobs), "total": len(jobs)}}

    def callback(self, task_id, **payload):
        request = Mock(headers={"content-type": "application/json"}, json=AsyncMock(return_value=payload))
        return asyncio.run(self.api.api_postprocess_worker_done(task_id, request))

    def test_truncated_summary_requires_complete_list_and_matches_exact_attempt(self):
        task_id = self.task(worker_job_id="new")
        old = {"id": "old", "task_id": task_id, "status": "worker_done", "output_path": str(self.output)}
        self.output.touch()
        status = self.snapshot(old)
        status["transcode_jobs"]["total"] = 2
        self.recovery.sync_worker(status)
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "unconfirmed")
        new = {"id": "new", "task_id": task_id, "status": "running", "progress": 0.6}
        self.compute.get_safe.return_value = ({"jobs": [old, new], "total": 2}, None)
        self.recovery.sync_worker(status)
        current = self.post.get_task(task_id)
        self.assertEqual(current["status"], "transcoding")
        self.assertEqual(current["data"]["worker_sync"]["progress"]["progress"], 0.6)
        self.activate.assert_not_called()

    def test_missing_requires_two_confirmations_with_grace_and_resets_on_disconnect(self):
        task_id = self.task(worker_job_id="job")
        with patch("time.time", return_value=1000):
            self.recovery.sync_worker(self.snapshot())
        with patch("time.time", return_value=1100):
            self.recovery.sync_worker({"online": False, "status": "ok"})
            self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "offline")
            self.recovery.sync_worker(self.snapshot())
        with patch("time.time", return_value=1159):
            self.recovery.sync_worker(self.snapshot())
            self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")
        with patch("time.time", return_value=1161):
            self.recovery.sync_worker(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["status"], "ready_to_run")
        self.assertEqual(self.callback(task_id, job_id="job", status="worker_done")["status"], "ignored")
        self.activate.assert_not_called()

    def test_stall_is_a_single_warning_and_new_progress_clears_it(self):
        task_id = self.task(worker_job_id="job")
        job = {"id": "job", "status": "running", "progress": 0.4}
        for now in (1000, 1121, 1300):
            with patch("time.time", return_value=now):
                self.recovery.sync_worker(self.snapshot({**job, "updated_at": now}))
        task = self.post.get_task(task_id)
        self.assertEqual(task["status"], "transcoding")
        self.assertEqual(task["data"]["worker_sync"]["state"], "stalled")
        self.assertEqual(sum(e["stage"] == "worker_sync_stalled" for e in self.post.list_events(task_id)), 1)
        self.recovery.sync_worker(self.snapshot({**job, "progress": 0.5}))
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "active")
        self.compute.post.assert_not_called()

    def test_registry_lost_with_existing_output_never_overwrites_or_activates_it(self):
        task_id = self.task(worker_job_id="job", worker_sync={"state": "missing", "since": 1})
        self.output.write_bytes(b"unconfirmed")
        self.recovery.sync_worker(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["error_code"], "worker_output_unconfirmed")
        self.assertEqual(self.output.read_bytes(), b"unconfirmed")
        self.activate.assert_not_called()
        self.compute.post.assert_not_called()

    def test_storage_history_gap_does_not_automatically_resend(self):
        task_id = self.task(worker_job_id="job", worker_sync={"state": "missing", "since": 1})
        status = self.snapshot()
        status["transcode_jobs"]["storage"] = {"status": "restored", "history_complete": False}
        self.recovery.sync_worker(status)
        self.assertEqual(self.post.get_task(task_id)["error_code"], "worker_history_uncertain")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.compute.post.assert_not_called()

    def test_review_works_offline_and_never_activates_or_deletes_existing_product(self):
        task_id = self.task(worker_job_id="job", worker_sync={"state": "missing", "since": 1})
        self.output.write_bytes(b"unconfirmed")
        self.recovery.sync_worker(self.snapshot())
        self.compute.get.side_effect = HTTPException(status_code=502, detail="offline")
        report = self.api.api_storage_report()
        self.assertEqual(report["database"]["status"], "unavailable")
        item, = report["products"]
        payload = {"scope": "controller", "task_id": task_id, "job_id": "job",
                   "stamp": item["output"]["stamp"], "action": "verify"}
        self.assertFalse(self.api.api_storage_action(payload)["ok"])
        for change in [{"action": "clean", "confirmed": True}, {"action": "keep"},
                       {"action": "keep", "confirmed": True, "job_id": "old"}]:
            with self.assertRaises(HTTPException):
                self.api.api_storage_action({**payload, **change})
        keep = {**payload, "action": "keep", "confirmed": True}
        self.assertEqual(self.api.api_storage_action(keep)["status"], "kept")
        self.assertEqual(self.api.api_storage_report()["products"], [])
        self.assertEqual(self.output.read_bytes(), b"unconfirmed")
        self.assertEqual(self.post.get_task(task_id)["status"], "failed")
        self.output.write_bytes(b"different version")
        self.assertEqual(len(self.api.api_storage_report()["products"]), 1)
        with self.assertRaises(HTTPException):
            self.api.api_storage_action(keep)
        self.activate.assert_not_called()

    def test_reappearance_resets_absence_and_does_not_redispatch(self):
        task_id = self.task(worker_job_id="job", worker_sync={"state": "missing", "since": 1})
        self.recovery.sync_worker(self.snapshot({"id": "job", "status": "queued"}))
        self.recovery.sync_worker(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "missing")
        self.compute.post.assert_not_called()

    def test_worker_failed_without_callback_releases_slot_even_at_full_progress(self):
        task_id = self.task(worker_job_id="job")
        self.recovery.sync_worker(self.snapshot({"id": "job", "status": "failed", "message": "完成前失败",
                                                 "error": "ffmpeg failed", "progress": 1}))
        self.assertEqual(self.post.get_task(task_id)["error_message"], "ffmpeg failed")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.activate.assert_not_called()

    def test_startup_reconciles_persisted_dispatch_and_does_not_replay_file_operations(self):
        sent = self.task("dispatching", worker_job_id="job")
        interrupted = self.task("version_validating")
        active = self.task("jellyfin_refreshing")
        self.post.add_version(av_id="TEST-001", path=str(self.output), source_type="transcode",
                              status="active", metadata={"task_id": active})
        self.services.postprocess.return_value = PostprocessService(self.root)
        self.compute.status.return_value = self.snapshot({"id": "job", "status": "running"})
        self.recovery.recover_on_startup()
        self.assertEqual(self.post.get_task(sent)["status"], "transcoding")
        self.assertEqual(self.post.get_task(interrupted)["error_code"], "controller_interrupted")
        self.assertEqual(self.post.get_task(active)["status"], "completed")
        self.compute.post.assert_not_called()
        self.activate.assert_not_called()

    def test_restart_resumes_persisted_completion_without_resending(self):
        self.output.touch()
        task_id = self.task("worker_done", worker_done={"job_id": "job", "status": "worker_done", "output_path": str(self.output)})
        self.recovery.recover_on_startup()
        self.activate.assert_called_once()
        self.assertEqual(self.activate.call_args.args, (task_id,))
        self.compute.post.assert_not_called()

    def test_only_matching_completion_can_claim_validation_once(self):
        task_id = self.task(worker_job_id="new")
        self.output.touch()
        for job_id in ("old", ""):
            self.assertEqual(self.callback(task_id, status="failed", job_id=job_id)["status"], "ignored")
        apply_local_result(self.post, task_id, {"status": "worker_done", "job_id": "old"}, self.activate)
        self.activate.assert_not_called()
        self.recovery.sync_worker(self.snapshot({"id": "new", "status": "worker_done", "output_path": str(self.output)}))
        self.assertEqual(self.callback(task_id, status="worker_done", job_id="new")["status"], "ignored")
        self.activate.assert_called_once()

    def test_remote_timeout_reconnects_to_original_job(self):
        self.post.update_settings({"auto_transcode_enabled": True})
        task_id = self.task("dispatching")
        self.compute.post.side_effect = HTTPException(status_code=502, detail="timeout")
        with patch("app.controller.postprocessing.dispatch.prepare_remote_output_path", return_value={}):
            result = self.dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        job_id = self.compute.post.call_args.args[1]["job_id"]
        self.assertEqual(result["reason"], "worker_ack_pending")
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_job_id"], job_id)
        self.recovery.sync_worker(self.snapshot({"id": job_id, "status": "running"}))
        self.assertEqual(self.post.get_task(task_id)["error_code"], "")
        self.compute.post.assert_called_once()

    def test_disabled_worker_does_not_promote_waiting_tasks_until_enabled(self):
        task_id = self.task("waiting_worker")
        self.recovery.refresh_worker_queue_readiness({"online": True, "compute_enabled": False})
        self.assertEqual(self.post.get_task(task_id)["status"], "waiting_worker")
        self.recovery.refresh_worker_queue_readiness({"online": True, "compute_enabled": True})
        self.assertEqual(self.post.get_task(task_id)["status"], "ready_to_run")

    def test_auto_queue_does_not_promote_cancelled_task_when_slots_fill(self):
        self.post.update_settings({"auto_transcode_enabled": True, "max_concurrency": 1})
        task_id = self.task("waiting_worker")

        def cancel_before_promotion():
            self.post.update_task(task_id, status="ignored", error_code="user_cancelled")
            return 1

        self.recovery.task_queue.active_postprocess_worker_count.side_effect = cancel_before_promotion
        result = self.recovery.task_queue.run_postprocess_queue()
        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "status_changed")
        self.assertEqual(self.post.get_task(task_id)["status"], "ignored")

    def test_disconnected_subtitles_resume_only_original_job_and_ignore_late_response(self):
        task_id = self.task("subtitle_processing", subtitle_job_id="sub")
        for _ in range(4):
            self.recovery.poll_subtitles({"online": False})
        self.compute.get.assert_not_called()
        self.compute.get.return_value = {"job": {"id": "wrong", "status": "completed"}}
        self.recovery.poll_subtitles(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["status"], "subtitle_processing")

        def cancel_during_request(path):
            self.assertEqual(path, "/api/subtitle/jobs/sub")
            self.post.update_task(task_id, status="ignored")
            return {"job": {"id": "sub", "status": "completed"}}

        self.compute.get.side_effect = cancel_during_request
        self.recovery.poll_subtitles(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["status"], "ignored")

    def test_worker_duplicate_submission_does_not_launch_second_encoder(self):
        payload = {"job_id": "unique", "task_id": "test", "input_path": str(self.root / "in.mp4"),
                   "output_path": str(self.output)}
        with patch.dict(transcode.transcode_jobs, clear=True), patch.object(transcode, "start_transcode_job") as start:
            for _ in range(2):
                transcode.create_transcode_job(payload, on_local_result=Mock())
            start.assert_called_once()
            with self.assertRaises(HTTPException) as raised:
                transcode.create_transcode_job({**payload, "task_id": "different"}, on_local_result=Mock())
            self.assertEqual(raised.exception.status_code, 409)

    def test_callback_can_finish_before_original_http_response(self):
        self.post.update_settings({"auto_transcode_enabled": True})
        task_id = self.task("dispatching")

        def fast_worker(path, payload, timeout):
            self.callback(task_id, job_id=payload["job_id"], status="worker_done", output_path=str(self.output))
            return {"status": "queued", "job_id": payload["job_id"]}

        self.compute.post.side_effect = fast_worker
        with patch("app.controller.postprocessing.dispatch.prepare_remote_output_path", return_value={}):
            self.dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        self.assertEqual(self.post.get_task(task_id)["status"], "worker_done")
        self.activate.assert_called_once()
