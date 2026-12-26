"""Regression coverage for the assembled subscription and postprocessing services."""

import os
import sqlite3
import threading
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient


class ControllerWorkflowTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(root / "data"),
                                     MEDIA_DIRS=str(root), TRASH_DIR=str(root / "trash"),
                                     COMPUTE_NODE_ONLY="0", SUBTITLE_BACKEND_URL="",
                                     SUBTITLE_API_TOKEN="local-test"))
        from app import main

        self.main = main
        for name in ("postprocess_service", "subscription_service", "system_settings_service", "app_log_service"):
            self.enterContext(patch.object(main, name, None))
        self.enterContext(patch.object(main, "send_notification_event"))
        self.client = TestClient(main.app)  # No lifespan: run scheduled work explicitly.
        self.addCleanup(self.client.close)

    def _cutover(self):
        subscriptions = self.main.get_subscription_service()
        subscriptions.update_settings({"poll_enabled": False})
        post = self.main.get_postprocess_service()
        post.update_settings({"worker_auto_run": False})
        post.set_automation_since(2_000_000_000)
        return post

    def _pause_after_transcode(self):
        from hashlib import sha256
        from app.controller.worker_results import guarded_activation
        from app.shared.transcode_output import file_identity

        post = self.main.get_postprocess_service()
        post.update_settings({"auto_transcode_enabled": True, "auto_subtitle_enabled": True})
        source = Path(os.environ["MEDIA_DIRS"]) / "source.mp4"
        source.write_bytes(b"original")
        product = source.with_name("product.mp4")
        product.write_bytes(b"encoded")
        key = post.create_task(av_id="TEST-561", task_type="subscription", status="worker_done",
                               target_codec="av1", needs_subtitle=True)["id"]
        receipt = {"task_id": key, "job_id": "job", "worker_id": "device", "status": "worker_done",
                   "output_sha256": sha256(product.read_bytes()).hexdigest()}
        post.update_task(key, input_path=str(source), output_path=str(product),
                         data={"worker_id": "device", "worker_job_id": "job", "worker_done": receipt,
                               "resume_input": file_identity(source), "queue_resumed_at": 2_000_000_001})
        self.enterContext(patch.object(self.main, "validate_video_output", return_value={"ok": True, "path": str(product)}))
        status = self.enterContext(patch.object(self.main, "subtitle_backend_status",
                                               return_value={"online": True, "compute_enabled": False}))
        submit = self.enterContext(patch.object(self.main, "submit_subtitle_job_for_path", return_value={"id": "sub"}))
        result = guarded_activation(post, self.main.validate_and_activate_postprocess_task, key, output_path=str(product))
        self.assertEqual(result["status"], "waiting_worker")
        self.assertEqual(post.active_worker_count(), 0)
        self.assertEqual(post.get_task(key)["data"]["pending_subtitle_for"], "job")
        submit.assert_not_called()
        status.return_value["compute_enabled"] = True
        return post, key, product, submit, receipt

    def test_standard_pause_preserves_only_the_bound_receipt(self):
        from app.controller.subscriptions.standard_runner import LibraryJob
        from app.controller.postprocessing import standard

        post, key, product, submit, receipt = self._pause_after_transcode()
        task = post.get_task(key)
        slot = Mock(source=Path(task["input_path"]))
        runner = object.__new__(LibraryJob)
        runner.job = dict(worker="device", record={"owner": "test"})
        runner.post, runner.task = post, key
        runner.verify, runner.compute = Mock(), Mock()
        runner.compute.status.return_value = {"online": True, "worker_id": "device"}
        runner.dispatch = Mock(side_effect=self.main.task_queue.api_run_postprocess_task)
        with patch.object(standard, "refresh", return_value=runner.job["record"]):
            with patch.dict(task["data"], pending_subtitle_for="foreign"), self.assertRaises(ValueError):
                runner.worker(slot, product, task)
            runner.worker(slot, product, task)
        runner.dispatch.assert_called_once_with(key)
        submit.assert_called_once()
        self.assertEqual(post.get_task(key)["status"], "subtitle_processing")
        self.assertEqual(post.get_task(key)["data"]["worker_done"], receipt)

    def test_resume_after_paused_transcode_only_dispatches_subtitles(self):
        post, key, product, submit, receipt = self._pause_after_transcode()
        claimed = self.main.task_queue.claim_postprocess_task_for_dispatch(post.get_task(key), 1)
        self.assertEqual(claimed["data"]["worker_done"], receipt)
        self.main.task_recovery._recover_interrupted(startup=True)
        self.assertEqual(post.get_task(key)["status"], "waiting_worker")
        with patch.object(self.main, "create_transcode_job") as encode:
            result = self.main.task_queue.api_run_postprocess_task(key)
        self.assertEqual(result["status"], "subtitle_processing")
        submit.assert_called_once_with(str(product))
        encode.assert_not_called()
        data = post.get_task(key)["data"]
        self.assertEqual(data["worker_done"], receipt)
        self.assertFalse(data["pending_subtitle_for"])

    def test_paused_transcode_rechecks_file_before_dispatching_subtitles(self):
        post, key, product, submit, _ = self._pause_after_transcode()
        product.write_bytes(b"altered")
        self.main.task_queue.api_run_postprocess_task(key)
        submit.assert_not_called()
        self.assertEqual(post.get_task(key)["error_code"], "worker_output_unconfirmed")

    def test_initialization_serializes_failed_product_import_with_active_writers(self):
        from app.controller import postprocess_service as storage
        post = self._cutover()
        task = post.create_task(av_id="TEST-000", task_type="subscription", status="ready_to_run")
        post.update_task(task["id"], status="failed", error_code="worker_output_unconfirmed",
                         output_path="product.mkv", input_path="input.mkv")
        original = storage._record_product

        def concurrent_poll(conn, row):
            other = sqlite3.connect(post.db_file, timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            finally:
                other.close()
            original(conn, row)

        with patch.object(storage, "_record_product", side_effect=concurrent_poll) as imported:
            reopened = storage.PostprocessService(post.db_file.parent)
        imported.assert_called_once()
        self.assertEqual(len(reopened.review_products(task["id"])), 1)
        self.assertEqual(post.review_products(task["id"]), reopened.review_products(task["id"]))

    def _old_download(self, post, name, marker):
        src = Path(os.environ["MEDIA_DIRS"]) / (name + ".mp4")
        src.write_bytes(b"video")
        task = post.create_task(av_id=name, task_type="subscription", status="waiting_worker",
                                data={"file_ready": {"ok": True, "path": str(src), "file_size": 5}})
        post.bind_qb_torrent(task_id=task["id"], av_id=name, torrent_hash=marker * 40, category="old",
                             tags="old", save_path=str(src.parent), status="downloaded")
        post.update_qb_torrent(marker * 40, progress=1.0)
        return post.update_task(task["id"], status="waiting_worker", input_path=str(src))

    def test_released_download_survives_restart_prioritizes_new_and_keeps_binding(self):
        from app.controller.postprocess_service import PostprocessService
        post = self._cutover()
        with patch("time.time", return_value=1_999_999_999):
            old = self._old_download(post, "TEST-111", "a")
            untouched = self._old_download(post, "TEST-222", "b")
        torrent = post.get_qb_torrent(old["torrent_hash"])
        with patch("time.time", return_value=2_000_000_001):
            resumed = self.main.task_queue.resume_downloaded_task(old["id"])
            self.assertEqual(resumed["created_at"], old["created_at"])
            with self.assertRaises(ValueError):
                self.main.task_queue.resume_downloaded_task(old["id"])
            new = post.create_task(av_id="TEST-333", task_type="external_qb", status="ready_to_run")
            post.update_task(new["id"], input_path="/media/downloads/TEST-333.mp4")
        self.main.postprocess_service = post = PostprocessService(post.db_file.parent)
        post.update_settings({"worker_auto_run": True, "auto_transcode_enabled": True, "max_concurrency": 1})
        self.assertEqual(post.list_tasks(automatic_only=True, order="asc", limit=1)[0]["id"], old["id"])
        self.assertEqual(post.get_qb_torrent(old["torrent_hash"]), torrent)
        self.assertEqual(post.list_qb_torrents(automatic_only=True), [])
        with (patch.object(self.main, "dispatch_postprocess_task", return_value={"status": "sent_to_worker"}) as run,
              patch.object(self.main, "subtitle_backend_status", return_value={"online": True})):
            self.main.run_postprocess_queue()
            self.assertEqual(run.call_args.args[0]["id"], new["id"])
            post.update_task(new["id"], status="completed")
            self.main.task_recovery.maintain_worker()
            self.assertEqual(run.call_count, 1)
            self.main.get_subscription_service().update_settings({"poll_enabled": True})
            self.main.task_recovery.maintain_worker()
            self.assertEqual(run.call_args.args[0]["id"], old["id"])
            self.assertEqual(run.call_count, 2)
            self.assertEqual(post.get_task(untouched["id"]), untouched)

    def _resumed_pipeline(self, *, enabled=True):
        post = self._cutover()
        with patch("time.time", return_value=1_999_999_999):
            jobs = [self._old_download(post, f"TEST-{500 + i}", str(i)) for i in range(4)]
        with patch("time.time", return_value=2_000_000_001):
            for task in jobs:
                self.main.task_queue.resume_downloaded_task(task["id"], overlap_subtitles=enabled)
        self.main.get_subscription_service().update_settings({"poll_enabled": True})
        post.update_settings({"auto_transcode_enabled": True, "auto_subtitle_enabled": True,
                              "worker_auto_run": True, "max_concurrency": 2})
        post.update_task(jobs[0]["id"], status="subtitle_processing", data={"subtitle_job_id": "asr"})
        post.update_task(jobs[1]["id"], status="transcoding")
        limits = {"subtitle": 2, "transcode": 2}
        status = {"online": True, "effective_config": {"safe_limits": limits}}
        self.enterContext(patch.object(self.main, "subtitle_backend_status", return_value=status))
        for name in ("recover_finished_worker_jobs", "recover_missing_worker_jobs"):
            self.enterContext(patch.object(self.main, name, return_value=[]))
        run = self.enterContext(patch.object(self.main, "dispatch_postprocess_task", return_value={"status": "sent_to_worker"}))
        return post, [t["id"] for t in jobs], limits, run

    def test_explicit_import_reuses_one_encoder_only_and_prioritizes_new_downloads(self):
        post, keys, limits, run = self._resumed_pipeline()
        with patch("time.time", return_value=2_000_000_002):
            new = self._old_download(post, "TEST-510", "a")
        self.assertEqual(self.main.api_run_postprocess_task(keys[2])["reason"], "concurrency_full")
        limits["subtitle"] = 1
        self.assertEqual(self.main.run_postprocess_queue()["status"], "concurrency_full")
        limits.update(subtitle=2, transcode=1)
        self.assertEqual(self.main.run_postprocess_queue()["status"], "concurrency_full")
        limits["transcode"] = 2
        self.assertEqual(self.main.run_postprocess_queue()["updated"], 1)
        self.assertEqual(run.call_args.args[0]["id"], new["id"])
        self.assertEqual(post.active_worker_count(), 3)
        self.assertEqual(self.main.run_postprocess_queue()["status"], "concurrency_full")
        run.assert_called_once()

    def test_maintenance_only_refills_an_overlapping_slot_while_automation_is_enabled(self):
        post, keys, _, run = self._resumed_pipeline()
        recovery = self.main.task_recovery
        for name in ("sync_worker", "refresh_worker_queue_readiness", "poll_subtitles"):
            self.enterContext(patch.object(type(recovery), name))
        post.update_settings({"worker_auto_run": False})
        recovery.maintain_worker()
        post.update_settings({"worker_auto_run": True})
        self.main.get_subscription_service().update_settings({"poll_enabled": False})
        recovery.maintain_worker()
        run.assert_not_called()
        self.main.get_subscription_service().update_settings({"poll_enabled": True})
        recovery.maintain_worker()
        recovery.maintain_worker()
        run.assert_called_once()
        self.assertIn(run.call_args.args[0]["id"], keys[2:])

    def test_overlap_requires_opt_in_and_excludes_subtitle_only_candidates(self):
        post, keys, limits, run = self._resumed_pipeline(enabled=False)
        self.assertEqual(self.main.run_postprocess_queue()["status"], "concurrency_full")
        post.update_task(keys[0], data={"queue_overlap_subtitles": True})
        for key in keys[2:]:
            post.update_task(key, data={"queue_subtitle_target": {"path": "existing.mkv"}})
        self.assertEqual(self.main.run_postprocess_queue()["status"], "concurrency_full")
        run.assert_not_called()

    def test_overlapping_claim_rechecks_the_stage_and_capacity_atomically(self):
        from app.controller.postprocess_service import WorkerCapacityFull
        post, keys, _, _ = self._resumed_pipeline()
        claim = self.main.task_queue.claim_postprocess_task_for_dispatch
        post.update_task(keys[0], status="cancel_pending")
        with self.assertRaises(WorkerCapacityFull):
            claim(post.get_task(keys[2]), 2, overlap_subtitles=True)
        post.update_task(keys[0], status="subtitle_processing")
        self.assertTrue(claim(post.get_task(keys[2]), 2, overlap_subtitles=True))
        with self.assertRaises(WorkerCapacityFull):
            claim(post.get_task(keys[3]), 2, overlap_subtitles=True)
        self.assertEqual(post.active_worker_count(), 3)

    def test_old_download_requires_same_source_at_resume_and_dispatch(self):
        post = self._cutover()
        old = self._old_download(post, "TEST-111", "a")
        p = Path(old["input_path"])
        with patch("time.time", return_value=2_000_000_001):
            p.write_bytes(b"bad")
            with self.assertRaises(ValueError):
                self.main.task_queue.resume_downloaded_task(old["id"])
            p.write_bytes(b"video")
            self.main.task_queue.resume_downloaded_task(old["id"])
            p.write_bytes(b"replaced")
            post.update_settings({"auto_transcode_enabled": True})
            with patch.object(self.main, "subtitle_backend_status", return_value={"online": True}):
                result = self.main.api_run_postprocess_task(old["id"])
            self.assertEqual(result["status"], "conflict")
            self.assertEqual(post.get_task(old["id"])["error_code"], "resume_conflict")

    def _existing_copy(self):
        from app.shared.transcode_output import file_identity
        post = self._cutover()
        with patch("time.time", return_value=1_999_999_999):
            old = self._old_download(post, "TEST-444", "a")
        with patch("time.time", return_value=2_000_000_001):
            self.main.task_queue.resume_downloaded_task(old["id"])
        folder = Path(os.environ["MEDIA_DIRS"]).resolve()
        video = folder / "existing.mkv"
        video.write_bytes(b"encoded")
        post.update_settings({"auto_transcode_enabled": True, "auto_subtitle_enabled": True,
                              "output_dir": str(folder / "processed"), "max_concurrency": 1})
        self.enterContext(patch.object(self.main, "backend_url", return_value="http://worker"))
        self.enterContext(patch.object(self.main, "subtitle_backend_status",
                                       return_value={"online": True, "isolated_subtitle_repair": True}))
        self.enterContext(patch.object(self.main, "current_subtitle_job_defaults",
                                       return_value={"translate": True, "translate_backend": "ollama"}))
        send = self.enterContext(patch.object(self.main, "remote_post_json",
                                              return_value={"job": {"id": "fresh", "status": "queued"}}))
        args = dict(video=video, identity=file_identity(video), duration=30.0, jellyfin_item="verified")
        return post, old, args, send

    def test_existing_library_copy_only_submits_subtitles_and_uses_one_slot(self):
        from app.controller.postprocessing.repairs import complete_job
        post, old, args, send = self._existing_copy()
        video = args["video"]
        bound = post.queue_missing_subtitles(old["id"], **args)
        self.assertEqual(bound["input_path"], old["input_path"])
        result = self.main.api_run_postprocess_task(old["id"])
        self.assertEqual(result["status"], "subtitle_processing", result)
        self.assertEqual(post.active_worker_count(), 1)
        self.assertEqual(send.call_args.args[0], "/api/subtitle/jobs")
        self.assertEqual(Path(send.call_args.args[1]["output_dir"]).parent,
                         video.parent / "processed" / ".moviemuse-repairs")
        self.main.api_run_postprocess_task(old["id"])
        send.assert_called_once()
        out = video.parent / "temporary.srt"
        out.write_text("1\n00:00:01,000 --> 00:00:03,000\n中文\n", encoding="utf-8")
        job = {"id": "fresh", "status": "completed", "translated_srt": str(out)}
        done = complete_job(post, result["task"], job, Mock(return_value={"ok": True}))
        self.assertEqual(done["task"]["error_code"], "")
        self.assertEqual(post.active_worker_count(), 0)
        self.assertEqual(video.read_bytes(), b"encoded")
        self.assertEqual(video.with_suffix(".zh-CN.srt").read_bytes(), out.read_bytes())
        self.assertIn("中文", video.with_suffix(".zh-CN.vtt").read_text(encoding="utf-8"))
        self.assertTrue(post.active_version(old["av_id"])["has_chinese_subtitle"])
        self.assertEqual(len(post.list_versions(old["av_id"])), 1)
        self.assertEqual(Path(old["input_path"]).read_bytes(), b"video")

    def test_import_rejects_existing_subtitle_or_raced_version_before_claim(self):
        post, old, args, send = self._existing_copy()
        video = args["video"]
        other = video.with_suffix(".zh-CN.srt")
        other.write_bytes(b"existing")
        with self.assertRaises(ValueError):
            post.queue_missing_subtitles(old["id"], **args)
        self.assertFalse(post.active_version(old["av_id"]))
        other.unlink()
        post.queue_missing_subtitles(old["id"], **args)
        with self.assertRaises(ValueError):
            post.queue_missing_subtitles(old["id"], **args)
        video.write_bytes(b"changed version")
        self.assertEqual(self.main.api_run_postprocess_task(old["id"])["status"], "conflict")
        send.assert_not_called()
        self.assertEqual(post.active_worker_count(), 0)

    def test_subtitle_only_vtt_race_does_not_overwrite_or_leave_half_a_pair(self):
        from app.controller.postprocessing.repairs import complete_job
        post, old, args, _ = self._existing_copy()
        post.queue_missing_subtitles(old["id"], **args)
        task = self.main.api_run_postprocess_task(old["id"])["task"]
        video = args["video"]
        vtt = video.with_suffix(".zh-CN.vtt")
        vtt.write_bytes(b"manual")
        out = video.parent / "temporary.srt"
        out.write_text("1\n00:00:01,000 --> 00:00:03,000\n中文\n", encoding="utf-8")
        job = {"id": "fresh", "status": "completed", "translated_srt": str(out)}
        done = complete_job(post, task, job, Mock(return_value={"ok": True}))
        self.assertEqual(done["task"]["error_code"], "subtitle_copy_failed")
        self.assertEqual(vtt.read_bytes(), b"manual")
        self.assertFalse(video.with_suffix(".zh-CN.srt").exists())
        self.assertFalse(post.active_version(old["av_id"])["has_chinese_subtitle"])

    def test_queued_repair_discards_a_result_if_video_changes_during_validation(self):
        from app.controller.postprocessing.repairs import complete_job
        post, old, args, _ = self._existing_copy()
        post.queue_missing_subtitles(old["id"], **args)
        task = self.main.api_run_postprocess_task(old["id"])["task"]
        video = args["video"]
        out = video.parent / "temporary.srt"
        out.write_text("1\n00:00:01,000 --> 00:00:03,000\n中文\n", encoding="utf-8")
        job = {"id": "fresh", "status": "completed", "translated_srt": str(out)}

        def replace_during_validation(*_, **kwargs):
            video.write_bytes(b"another version")
            return {"ok": True}

        done = complete_job(post, task, job, replace_during_validation)
        self.assertEqual(done["task"]["error_code"], "subtitle_version_changed")
        self.assertFalse(video.with_suffix(".zh-CN.srt").exists())
        self.assertFalse(video.with_suffix(".zh-CN.vtt").exists())
        self.assertFalse(post.active_version(old["av_id"])["has_chinese_subtitle"])

    def test_cutover_survives_restart_and_queue_claim_cannot_bypass_it(self):
        from app.controller.postprocess_service import PostprocessService
        post = self._cutover()
        with patch("time.time", return_value=1_999_999_999):
            old = post.create_task(av_id="TEST-001", task_type="external_qb", status="waiting_worker")
        old = post.update_task(old["id"], input_path="/media/old/TEST-001.mp4")
        with patch("time.time", return_value=2_000_000_000):
            new = post.create_task(av_id="TEST-002", task_type="external_qb", status="waiting_worker")
        post.update_task(new["id"], input_path="/media/downloads/TEST-002.mp4")
        post.update_settings({"worker_auto_run": True, "automation_since": 0, "auto_transcode_enabled": True})
        self.main.postprocess_service = post = PostprocessService(post.db_file.parent)
        self.assertEqual(post.get_settings()["automation_since"], 2_000_000_000)
        with self.assertRaises(ValueError):
            post.set_automation_since(None)
        dispatched = []

        def dispatch(task):
            dispatched.append(task["id"])
            post.update_task(task["id"], status="sent_to_worker")
            return {"task_id": task["id"], "status": "sent_to_worker"}

        with (patch.object(self.main, "dispatch_postprocess_task", side_effect=dispatch),
              patch.object(self.main, "subtitle_backend_status", return_value={"online": True}),
              patch.object(self.main, "get_subtitle_service") as subtitles):
            subtitles.return_value.list_jobs.return_value = []
            self.main.task_recovery.recover_on_startup()
            self.assertEqual(post.get_task(old["id"]), old)
            self.assertEqual(self.main.api_run_postprocess_task(old["id"])["reason"], "before_automation_start")
            batch = self.main.run_selected_postprocess_tasks([old["id"]])
            self.assertEqual(batch["skipped"][0]["reason"], "before_automation_start")
            self.assertIsNone(post.update_task(old["id"], guard_dispatch=True, status="dispatching"))
            result = self.main.poll_postprocess_once()
            self.assertEqual(result["queue_auto_run"]["status"], "dispatched")
            self.assertEqual(dispatched, [new["id"]])
            self.assertEqual(post.get_task(old["id"]), old)
            history = self.main.api_task_center(scope="history")
            self.assertEqual(history["counts"]["paused"], 1)
            self.assertFalse(history["items"][0]["can_run"])
            self.assertEqual(history["items"][0]["raw"]["id"], old["id"])

    def test_cutover_is_applied_before_limits_and_to_both_qb_timestamps(self):
        post = self._cutover()
        ids = []
        for i, (created, bound) in enumerate([(100, 100), (200, 2_000_000_001), (2_000_000_001, 2_000_000_002)]):
            with patch("time.time", return_value=created):
                row = post.create_task(av_id=f"TEST-00{i}", task_type="subscription", status="downloading")
                ids.append(row["id"])
            with patch("time.time", return_value=bound):
                post.bind_qb_torrent(task_id=row["id"], av_id=row["av_id"], torrent_hash=str(i+1)*40,
                                     category="moviemuse", tags="moviemuse", save_path="/media/downloads")
        self.assertEqual(post.list_qb_torrents(automatic_only=True, limit=1)[0]["task_id"], ids[2])
        self.assertEqual(post.list_tasks(automatic_only=True, limit=1, order="asc")[0]["id"], ids[2])
        self.assertEqual(len(post.list_tasks()), 3)
        post.set_automation_since(None)
        self.assertEqual(len(post.list_qb_torrents(automatic_only=True)), 3)

    def test_external_qb_requires_new_original_timestamp_and_matching_folder(self):
        from app.controller.postprocessing.downloads import external_qb_adoption_match
        settings = {"allowed_categories": ["moviemuse"], "required_tags": ["moviemuse"],
                    "download_dir": "/media/downloads", "automation_since": 200}
        base = {"category": "moviemuse", "tags": "moviemuse", "save_path": "/media/downloads"}
        for timestamp in (None, 0, 199, True, "bad", float("nan"), float("inf")):
            self.assertFalse(external_qb_adoption_match(dict(base, added_on=timestamp), settings)["ok"])
        self.assertTrue(external_qb_adoption_match(dict(base, added_on=200), settings)["ok"])
        self.assertFalse(external_qb_adoption_match(dict(base, added_on=201, save_path="/media/downloads2"), settings)["ok"])
        with self.assertRaises(ValueError):
            external_qb_adoption_match(base, dict(settings, automation_since=""))
        settings.pop("automation_since")
        self.assertTrue(external_qb_adoption_match(base, settings)["ok"])

    def test_preexisting_subscriptions_stay_idle_but_a_new_wash_can_run(self):
        self._cutover()
        download = Mock(return_value={"status": "ok"})
        acquire = Mock()
        acquire.download_wash_from_mteam.return_value = {"status": "ok"}
        records = [
            {"id": "TEST-001", "subscribed_at": 1, "wash": {"mode": "chinese", "requested_at": 1, "status": "requested"}},
            {"id": "TEST-002", "subscribed_at": 2, "wash": {"mode": "chinese", "requested_at": 2_000_000_001, "status": "requested"}},
            {"id": "TEST-003", "subscribed_at": 2_000_000_000},
        ]
        polling = replace(self.main.subscription_polling, download_av_from_mteam=download, acquisition=acquire,
                          subscribed_avs_with_global_filter=lambda context: records)
        polling.download_pending_subscriptions()
        polling.download_pending_wash_subscriptions()
        download.assert_called_once_with(records[2])
        acquire.download_wash_from_mteam.assert_called_once_with(records[1], "chinese")

    def test_polling_records_one_postprocess_run_per_minute(self):
        store = self.main.get_subscription_service()
        store.update_settings({"poll_enabled": True, "postprocess_cron": "*/5 * * * *"})
        clock = datetime(2026, 3, 2, 12, 35)
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        recovery = Mock()
        recovery.poll_postprocess_once.return_value = {"checked": 3}
        scheduler = replace(self.main.subscription_schedule, subscription_poll_stop=stop,
                            task_recovery=recovery)
        with patch("app.controller.subscriptions.schedule.local_now", return_value=clock):
            scheduler.subscription_poll_loop()
        recovery.poll_postprocess_once.assert_called_once_with()
        self.assertEqual(store.get_settings()["last_postprocess_poll_minute"], "2026-03-02 12:35")
        self.assertEqual(self.client.get("/api/subscriptions/tasks").status_code, 401)
        with patch.object(self.main.auth, "current_console_user", return_value="tester"):
            tasks = self.client.get("/api/subscriptions/tasks").json()["tasks"]
        task = next(t for t in tasks if t["id"] == "postprocess_qb")
        self.assertEqual(task["last_result"]["result"], {"checked": 3})

    def _run_poll_ticks(self, ticks, settings):
        services, stop, recovery = Mock(), Mock(), Mock()
        stop.is_set.side_effect = [False] * len(settings) + [True]
        services.subscriptions.return_value.get_settings.side_effect = settings
        schedule = replace(self.main.subscription_schedule, services=services,
                           subscription_poll_stop=stop, task_recovery=recovery)
        with patch("app.controller.subscriptions.schedule.local_now", side_effect=ticks), \
                patch("app.controller.subscriptions.schedule.backup_if_due"), \
                patch.object(type(schedule), "run_subscription_task") as task:
            schedule.subscription_poll_loop()
        self.assertEqual(stop.wait.call_count, len(settings))
        return [(c.args[0], c.kwargs["minute_key"]) for c in task.call_args_list]

    def test_slow_validation_recovers_only_latest_missed_qb_poll(self):
        config = {"poll_enabled": True, "postprocess_cron": "*/5 * * * *", "av_cron": "50 19 * * *"}
        ticks = [datetime(2026, 12, 26, 19, m) for m in (49, 52, 52, 55)]
        self.assertEqual(self._run_poll_ticks(ticks, [config] * 4), [
            ("postprocess_qb", "2026-12-26 19:50"),
            ("postprocess_qb", "2026-12-26 19:55"),
        ])
        midnight = [datetime(2026, 12, 26, 23, 54), datetime(2026, 12, 27, 0, 2)]
        self.assertEqual(self._run_poll_ticks(midnight, [config] * 2),
                         [("postprocess_qb", "2026-12-27 00:00")])

    def test_no_qb_replay_after_pause_cron_change_or_recorded_run(self):
        config = {"poll_enabled": True, "postprocess_cron": "*/5 * * * *"}
        times = [datetime(2026, 12, 26, 19, m) for m in (49, 52)]
        for settings in ([config, dict(config, poll_enabled=False), config],
                         [dict(config, postprocess_cron="0 * * * *"), config],
                         [config, dict(config, last_postprocess_poll_minute="2026-12-26 19:50")],
                         [config]):
            with self.subTest(settings=settings):
                self.assertEqual(self._run_poll_ticks(times if len(settings) > 1 else times[1:], settings), [])
        self.assertEqual(self._run_poll_ticks([times[0], datetime(2026, 12, 26, 19, 55)], [config] * 2),
                         [("postprocess_qb", "2026-12-26 19:55")])

    def test_qb_catchup_persists_scheduled_minute_and_skips_second_worker_sync(self):
        store = self.main.get_subscription_service()
        store.update_settings({"poll_enabled": True, "postprocess_cron": "*/5 * * * *"})
        stop, recovery = Mock(), Mock()
        stop.is_set.side_effect = [False, False, False, True]
        recovery.poll_postprocess_once.return_value = {"checked": 1}
        schedule = replace(self.main.subscription_schedule, subscription_poll_stop=stop,
                           task_recovery=recovery)
        ticks = [datetime(2026, 12, 26, 19, minute, 42) for minute in (48, 49, 52)]
        with patch("app.controller.subscriptions.schedule.local_now", side_effect=ticks):
            schedule.subscription_poll_loop()
        recovery.poll_postprocess_once.assert_called_once_with()
        recovery.maintain_worker.assert_called_once_with()
        self.assertEqual(store.get_settings()["last_postprocess_poll_minute"], "2026-12-26 19:50")

    def test_blocked_catalog_does_not_delay_or_repeat_qb_poll(self):
        store = self.main.get_subscription_service()
        store.update_settings({"poll_enabled": True, "postprocess_cron": "*/5 * * * *", "actress_cron": "0 21 * * *"})
        stop, blocked, release, polled = (threading.Event() for _ in range(4))
        recovery, catalog = Mock(), Mock()

        def slow_lookup():
            blocked.set()
            release.wait(5)
            return {"checked": 1, "added": [], "errors": []}

        catalog.poll_subscriptions_once.side_effect = slow_lookup
        recovery.poll_postprocess_once.side_effect = lambda: polled.set() or {"checked": 0}
        schedule = replace(self.main.subscription_schedule, subscription_poll_stop=stop, task_recovery=recovery,
                           subscription_polling=catalog)
        first = threading.Thread(target=schedule.catalog_poll_loop, daemon=True)
        second = threading.Thread(target=schedule.subscription_poll_loop, daemon=True)
        with patch("app.controller.subscriptions.schedule.local_now", return_value=datetime(2026, 12, 26, 21, 0)):
            try:
                first.start()
                self.assertTrue(blocked.wait(2))
                second.start()
                self.assertTrue(polled.wait(2))
            finally:
                stop.set()
                release.set()
                first.join(3)
                if second.ident:
                    second.join(3)
        self.assertFalse(first.is_alive() or second.is_alive())
        recovery.poll_postprocess_once.assert_called_once_with()
        catalog.poll_subscriptions_once.assert_called_once_with()
        for key in ("last_poll_minute", "last_postprocess_poll_minute"):
            self.assertEqual(store.get_settings()[key], "2026-12-26 21:00")

    def test_catalog_preserves_download_order_and_honors_pause(self):
        store = self.main.get_subscription_service()
        store.update_settings({"poll_enabled": True, "av_cron": "0 22 * * *", "wash_cron": "0 22 * * *"})
        for pause, expected in ((False, ["av_download", "wash_download"]), (True, ["av_download"])):
            stop = threading.Event()
            schedule = replace(self.main.subscription_schedule, subscription_poll_stop=stop)
            called = []

            def run(task_id, *, minute_key):
                called.append(task_id)
                if pause:
                    store.update_settings({"poll_enabled": False})

            with patch("app.controller.subscriptions.schedule.local_now", return_value=datetime(2026, 12, 26, 22, 0)), \
                    patch.object(type(schedule), "run_subscription_task", side_effect=run), \
                    patch.object(stop, "wait", side_effect=lambda _: stop.set()):
                schedule.catalog_poll_loop()
            self.assertEqual(called, expected)

    def test_cancelled_wash_ignores_late_worker_callback(self):
        subscriptions = self.main.get_subscription_service()
        post = self.main.get_postprocess_service()
        av_id = "TEST-001"
        subscriptions.subscribe_av({"id": av_id, "title": "Test"})
        task = post.create_task(av_id=av_id, task_type="wash_chinese", status="transcoding")
        task_id = task["id"]
        subscriptions.update_av_wash(av_id, {"mode": "chinese", "status": "downloading", "task_id": task_id})
        with patch.object(self.main.auth, "current_console_user", return_value="tester"):
            response = self.client.post(f"/api/subscriptions/av/{av_id}/wash",
                                        json={"mode": "chinese", "status": "cancelled"})
        self.assertEqual(response.status_code, 200)
        callback = f"/api/postprocess/tasks/{task_id}/worker-done"
        self.assertEqual(self.client.post(callback, json={}).status_code, 401)
        with patch.object(self.main, "validate_and_activate_postprocess_task") as activate:
            response = self.client.post(callback, headers={"X-API-Key": "local-test"},
                                        json={"status": "worker_done"})
        self.assertEqual(response.json()["status"], "ignored")
        activate.assert_not_called()
        self.assertEqual(post.get_task(task_id)["status"], "ignored")
        self.assertEqual(subscriptions.get_subscribed_av()[0]["wash"]["status"], "cancelled")

    def test_manual_actor_identity_round_trip(self):
        endpoint = "/api/subscriptions/actor-identities"
        with patch.object(self.main.auth, "current_console_user", return_value="tester"):
            saved = self.client.post(endpoint, json={"display_name": "Test Name", "aliases": ["Test Alias"]})
            self.assertEqual(saved.status_code, 200)
            records = self.client.get(endpoint, params={"q": "Test Alias"}).json()["identities"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["canonical_id"], saved.json()["identity"]["canonical_id"])
