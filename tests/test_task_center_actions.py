"""Task center regressions with isolated SQLite data and a simulated worker."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from fastapi import HTTPException

from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing.api import PostprocessAPI
from app.controller.postprocessing.dispatch import TaskDispatch
from app.controller.postprocessing.queue import TaskQueue
from app.controller.postprocessing.task_center import TaskCenter, task_center_item


class TaskCenterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.post = PostprocessService(self.root)
        services = Mock()
        services.postprocess.return_value = self.post
        self.worker = Mock()
        self.worker.backend_url.return_value = "http://worker"
        self.worker.status.return_value = {"online": True}
        self.worker.subtitle_jobs.return_value = {"jobs": []}
        self.center = TaskCenter(services, self.worker)
        self.dispatch = Mock()
        self.active = Mock(return_value=0)
        self.queue = TaskQueue(services, self.worker, self.active, self.dispatch, Mock(return_value=[]), Mock(return_value=[]))
        self.api = PostprocessAPI(services, self.worker, self.queue.api_run_postprocess_task, Mock(), Mock(), self.queue, Mock(), Mock())
        self.post.update_settings({"auto_transcode_enabled": False, "auto_subtitle_enabled": True, "max_concurrency": 1})

    def task(self, name, *, status="ready_to_run", worker=False, missing=False):
        task = self.post.create_task(av_id=name, task_type="subscription", status=status, needs_subtitle=worker)
        if not missing:
            self.post.update_task(task["id"], input_path=str(self.root / f"{name}.mp4"))
        return task["id"]

    def test_mixed_batch_reports_each_distinct_task_in_request_order(self):
        local = self.task("local")
        worker = self.task("worker", worker=True)
        deferred = self.task("later", worker=True, status="waiting_worker")
        missing = self.task("missing", missing=True)
        done = self.task("done", status="completed")
        self.dispatch.side_effect = [
            {"status": "failed", "validation": {"reason": "视频校验失败"}},
            {"status": "subtitle_processing"},
        ]
        ids = [worker, missing, done, local, "unknown", deferred]
        batch = self.queue.run_selected_postprocess_tasks(ids + [worker, "", f" {local} "])
        self.assertEqual(batch["status"], "partial")
        self.assertEqual((batch["selected"], batch["updated"], batch["failed"], batch["deferred"]), (6, 1, 1, 1))
        self.assertEqual([item["task_id"] for item in batch["results"]], ids)
        self.assertEqual([item["outcome"] for item in batch["results"]],
                         ["accepted", "waiting", "skipped", "failed", "skipped", "waiting"])
        self.assertEqual(batch["results"][3]["error"], "视频校验失败")
        self.assertEqual(batch["results"][4]["reason"], "not_found")
        self.assertEqual(self.dispatch.call_count, 2)
        self.assertEqual(self.post.get_task(missing)["status"], "waiting_input")
        self.assertEqual(self.post.get_task(deferred)["status"], "ready_to_run")

    def test_offline_and_full_queue_do_not_count_as_dispatches(self):
        worker = self.task("worker", worker=True)
        self.worker.status.return_value = {"online": False}
        offline = self.queue.run_selected_postprocess_tasks([worker])
        self.assertEqual(offline["results"][0]["reason"], "worker_offline")
        self.assertEqual((offline["updated"], offline["waiting"]), (0, 1))
        self.worker.status.return_value = {"online": True}
        self.active.return_value = 1
        full = self.queue.run_selected_postprocess_tasks([worker])
        self.assertEqual(full["results"][0]["reason"], "concurrency_full")
        self.assertEqual((full["updated"], full["queued"]), (0, 1))
        self.dispatch.assert_not_called()

    def test_local_conflict_and_exception_do_not_abort_next_task(self):
        ids = [self.task(name) for name in ("conflict", "exception", "success")]
        self.dispatch.side_effect = [{"status": "conflict", "message": "版本冲突"}, RuntimeError("文件不可读"), {"status": "completed"}]
        batch = self.queue.run_selected_postprocess_tasks(ids)
        self.assertEqual((batch["updated"], batch["failed"]), (1, 2))
        self.assertEqual(batch["failures"][0]["error"], "版本冲突")
        self.assertIn("文件不可读", batch["failures"][1]["error"])
        self.assertEqual(self.post.get_task(ids[1])["status"], "ready_to_run")

    def test_late_worker_reply_and_exception_do_not_revive_cancelled_tasks(self):
        dispatch = TaskDispatch(self.queue.services, self.worker, Mock(), Mock())
        self.dispatch.side_effect = dispatch.dispatch_postprocess_task
        for fail in (False, True):
            task_id = self.task(f"late-{fail}", worker=True)
            self.post.update_task(task_id, output_path=str(self.root / "output.mp4"))

            def cancel_while_dispatching(path):
                self.api.api_cancel_postprocess_task(task_id)
                if fail:
                    raise RuntimeError("连接中断")
                return {"status": "queued", "id": "subtitle"}

            self.worker.submit_subtitle.side_effect = cancel_while_dispatching
            batch = self.queue.run_selected_postprocess_tasks([task_id])
            self.assertEqual(batch["results"][0]["outcome"], "skipped")
            self.assertEqual(batch["updated"], 0)
            self.assertEqual(self.post.get_task(task_id)["status"], "ignored")

    def test_worker_rejection_without_exception_rolls_back_with_error(self):
        task_id = self.task("rejected", worker=True)
        self.post.update_task(task_id, output_path=str(self.root / "output.mp4"))
        self.worker.submit_subtitle.return_value = {"status": "error", "message": "算力端未就绪"}
        self.dispatch.side_effect = TaskDispatch(self.queue.services, self.worker, Mock(), Mock()).dispatch_postprocess_task
        batch = self.queue.run_selected_postprocess_tasks([task_id])
        self.assertEqual(batch["failed"], 1)
        self.assertIn("算力端未就绪", batch["results"][0]["error"])
        self.assertEqual(self.post.get_task(task_id)["status"], "ready_to_run")

    def test_stale_retry_or_delete_cannot_overwrite_active_task(self):
        task_id = self.task("stale", status="failed")
        snapshot = self.post.get_task(task_id)
        self.post.update_task(task_id, status="sent_to_worker")
        self.assertIsNone(self.queue.reset_postprocess_task_for_retry(snapshot))
        with self.assertRaises(HTTPException) as raised:
            self.api.api_retry_postprocess_task(task_id)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIsNone(self.post.delete_task(task_id))
        self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")
        self.dispatch.assert_not_called()

    def test_current_history_and_status_filters_use_same_latest_attempt(self):
        self.worker.subtitle_jobs.return_value = {"jobs": [
            {"id": "old", "video_path": "A.mp4", "status": "completed", "updated_at": 1},
            {"id": "new", "video_path": "a.mp4", "status": "failed", "updated_at": 2},
            {"id": "active", "video_path": "b.mp4", "status": "translating", "message": "等待翻译字幕", "updated_at": 3},
            {"id": "previous", "video_path": "b.mp4", "status": "completed", "updated_at": 4},
            {"id": "cancel", "status": "cancelled", "updated_at": 5},
        ]}
        self.task("checking", status="version_validating")
        self.post.update_task(self.task("cancelled"), status="ignored", error_code="user_cancelled")
        current = self.center.api_task_center()
        self.assertEqual(current["counts"], dict(total=5, current=3, history=3, failed=1, running=1, waiting=1, completed=0, detached=0))
        failed = self.center.api_task_center(category="failed")["items"]
        self.assertEqual([item["raw"]["id"] for item in failed], ["new"])
        self.assertTrue(failed[0]["can_retry"])
        waiting = self.center.api_task_center(category="waiting")["items"][0]
        self.assertEqual(waiting["status_key"], "translation_queued")
        self.assertTrue(waiting["cancel_before_delete"])
        history = self.center.api_task_center(scope="history")
        self.assertEqual([item["status_key"] for item in history["items"]], ["cancelled", "cancelled", "failed"])

    def test_display_category_does_not_decide_cancellation_or_repair_eligibility(self):
        task = {"status": "completed", "error_code": "other;subtitle_failed", "data": {"qb_state": "missingFiles"}}
        completed = task_center_item("postprocess", task)
        self.assertEqual(completed["status_key"], "detached")
        self.assertTrue(completed["can_retry"])
        self.assertFalse(completed["cancel_before_delete"])
        running = task_center_item("postprocess", {**task, "status": "downloading"})
        self.assertEqual(running["status_key"], "failed")
        self.assertTrue(running["cancel_before_delete"])
        self.assertFalse(running["can_retry"])
