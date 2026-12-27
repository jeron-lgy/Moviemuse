"""Task center regressions with isolated SQLite data and a simulated worker."""

import unittest
from concurrent.futures import ThreadPoolExecutor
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

    def test_same_av_is_held_across_all_dispatch_paths_without_using_a_slot(self):
        first = self.task("TST-123", worker=True, status="waiting_worker")
        snapshot = self.post.get_task(first)
        other = self.post.create_task(av_id="tst123", task_type="external_qb", status="ready_to_run")
        self.post.update_task(other["id"], input_path="other.mp4", torrent_hash="other")
        failed = self.task("TST-123", status="failed")
        self.assertIsNone(self.queue.claim_postprocess_task_for_dispatch(snapshot, 2))
        self.assertIsNone(self.queue.claim_postprocess_task_for_dispatch(snapshot, None))
        self.assertEqual(self.queue.api_run_postprocess_task(first)["reason"], "same_av_conflict")
        self.assertEqual(self.api.api_retry_postprocess_task(failed)["reason"], "same_av_conflict")
        self.assertEqual(self.post.get_task(failed)["status"], "failed")
        batch = self.queue.run_selected_postprocess_tasks([other["id"]])
        self.assertEqual(batch["results"][0]["reason"], "same_av_conflict")
        items = self.center.api_task_center(scope="review")["items"]
        self.assertEqual({i["raw"]["id"] for i in items if i["raw"].get("dispatch_blocked") and not i["can_run"]},
                         {first, other["id"]})
        held = next(i for i in items if i["raw"]["id"] == failed)
        self.assertFalse(held["can_retry"])
        self.assertTrue(held["raw"]["retry_blocked"])
        free = self.task("TST-1234", worker=True)
        self.dispatch.return_value = {"status": "sent_to_worker"}
        result = self.queue.run_postprocess_queue()
        self.assertEqual({i["task_id"] for i in result["skipped"]}, {first, other["id"]})
        self.assertEqual(self.dispatch.call_count, 1)
        self.assertEqual(self.dispatch.call_args.args[0]["id"], free)
        self.assertEqual(self.post.get_task(first), snapshot)
        self.post.update_task(other["id"], status="transcoding")
        self.assertEqual(self.queue.api_run_postprocess_task(first)["reason"], "same_av_conflict")
        self.post.update_task(other["id"], status="ignored")
        self.post.update_task(free, status="completed")
        self.assertEqual(self.queue.api_run_postprocess_task(first)["status"], "sent_to_worker")

    def test_concurrent_clicks_only_one_claim_no_false_capacity_notification(self):
        key = self.task("ABC-123", worker=True)
        snapshot = self.post.get_task(key)
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(lambda _: self.queue.claim_postprocess_task_for_dispatch(snapshot, 1), range(6)))
        self.assertEqual(sum(bool(item) for item in claims), 1)
        self.assertEqual(self.queue.defer_task(snapshot)["reason"], "status_changed")
        self.assertEqual(self.post.get_task(key)["status"], "dispatching")
        self.assertNotIn("worker_concurrency_full", [e["stage"] for e in self.post.list_events(key)])

    def test_single_live_task_blocks_only_matching_history_retries(self):
        old = self.task("ABC-123", status="failed")
        peer = self.task("abc123", status="ignored")
        active = self.task("ABC-123")
        self.assertEqual(self.post.dispatch_conflicts(include_retries=True), {old, peer})
        self.assertEqual(self.post.dispatch_conflicts(), set())
        self.post.update_task(active, status="completed")
        self.assertFalse(self.post.dispatch_conflicts(include_retries=True))

    def test_simultaneous_retries_cannot_revive_two_tasks_for_one_film(self):
        ids = [self.task("TST-222", status="failed") for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda key: self.post.claim_task_status(key, {"failed"}, "ready_to_run"), ids,
            ))
        self.assertEqual(sum(bool(item) for item in results), 1)
        self.assertEqual({self.post.get_task(key)["status"] for key in ids}, {"ready_to_run", "failed"})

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

            def cancel_while_dispatching(path, *, task_id=task_id, fail=fail):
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

    def test_verified_existing_and_duplicate_downloads_are_history_not_failures(self):
        self.worker.subtitle_jobs.return_value = {"jobs": []}
        for code in ("queue_duplicate", "queue_existing"):
            self.post.update_task(self.task(code), status="ignored", error_code=code)
        self.post.update_task(self.task("unverified"), status="ignored", error_code="protected_check_failed")
        self.assertEqual(self.center.api_task_center()["counts"]["failed"], 1)
        history = self.center.api_task_center(scope="history")["items"]
        skipped = [item for item in history if item["status_key"] == "skipped"]
        self.assertEqual(len(skipped), 2)
        self.assertFalse(any(item["can_run"] or item["can_retry"] for item in skipped))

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
        self.assertEqual(current["counts"], dict(total=5, current=2, review=1, history=2, failed=1, running=1,
                                                 waiting=1, completed=0, detached=0, blocked=0, paused=0, cancelled=2,
                                                 skipped=0, archived=0))
        failed = self.center.api_task_center(scope="review", category="failed")["items"]
        self.assertEqual([item["raw"]["id"] for item in failed], ["new"])
        self.assertTrue(failed[0]["can_retry"])
        waiting = self.center.api_task_center(category="waiting")["items"][0]
        self.assertEqual(waiting["status_key"], "translation_queued")
        self.assertTrue(waiting["cancel_before_delete"])
        history = self.center.api_task_center(scope="history")
        self.assertEqual([item["status_key"] for item in history["items"]], ["cancelled", "cancelled"])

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
