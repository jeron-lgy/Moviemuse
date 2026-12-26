"""Subtitle repair must not activate, replace or cancel the original video."""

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
from app.controller.postprocessing.repairs import POLL_ERROR_LIMIT
from app.controller.postprocessing.task_center import task_center_postprocess_status_key
from app.controller.subscriptions.library import SubscriptionLibrary
from app.controller.subscriptions.wash import WashRequests
from app.controller.subtitles.jobs import SubtitleJobs
from app.controller.worker_results import apply_local_result
from app.shared.jobs import job_payload
from app.shared.subtitle_service import SubtitleJob, SubtitleService, SubtitleSettings


class SubtitleRepairTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.root), MEDIA_DIRS=str(self.root)))
        self.video = self.root / "A.mkv"
        self.video.write_bytes(b"original")
        self.destination = self.root / "A.zh-CN.srt"
        self.destination.write_text("previous", encoding="utf-8")
        self.output = self.root / "worker.srt"
        self.output.write_text("1\n00:00:00,000 --> 00:00:01,000\n中文字幕\n", encoding="utf-8")
        self.post = PostprocessService(self.root)
        self.av_id = "TEST-001"
        self.version = self.add_version(self.video)
        task = self.post.create_task(
            av_id=self.av_id, task_type="wash_4k", status="completed", needs_subtitle=True,
            data={"version_id": self.version["id"], "subtitle_failure": {"subtitle_job_id": "source"}},
        )
        self.id = task["id"]
        self.post.update_task(self.id, output_path=str(self.video), error_code="subtitle_failed")
        services = Mock()
        services.postprocess.return_value = self.post
        self.compute = Mock()
        self.compute.backend_url.return_value = "http://worker"
        self.compute.status.return_value = {"online": True, "isolated_subtitle_repair": True}
        self.compute.subtitle_defaults.return_value = {"translate_backend": "google"}
        self.compute.post.return_value = {"job": {"id": "retry", "status": "queued"}}
        self.api = PostprocessAPI(services, self.compute, Mock(), Mock(), Mock(), Mock(), Mock(), Mock())
        self.validate = Mock(return_value={"ok": True})
        self.activation = MediaActivation(services, Mock(), Mock(), Mock(), Mock(), self.validate, Mock())
        self.activation.task_dispatch.compute = self.compute
        self.fetch = self.activation.task_dispatch.subtitle_job_status
        self.completed = {"id": "retry", "status": "completed", "translated_srt": str(self.output)}
        self.fetch.return_value = self.completed

    def add_version(self, path):
        return self.post.add_version(av_id=self.av_id, path=str(path), source_type="wash_4k", status="active")

    def retry(self):
        return self.api.api_retry_postprocess_task(self.id)["task"]

    def poll(self):
        self.activation.poll_subtitle_postprocess_once()
        return self.post.get_task(self.id)

    def assert_preserved(self, code):
        task = self.post.get_task(self.id)
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["error_code"], code)
        self.assertFalse(task["data"].get("subtitle_repair_only"))
        self.assertFalse(self.post.get_version(self.version["id"])["has_chinese_subtitle"])
        self.assertEqual(self.destination.read_text(encoding="utf-8"), "previous")
        self.assertEqual(self.video.read_bytes(), b"original")
        self.activation.validate_video_output.assert_not_called()
        self.activation.refresh_jellyfin_library.assert_not_called()

    def test_successful_repair_refreshes_one_item_only_once_and_keeps_subtitle_on_refresh_error(self):
        self.activation.services.system_settings.return_value.get.return_value = {"jellyfin": {"url": "http://jf"}}
        self.retry()
        with patch("app.controller.postprocessing.activation.refresh_subtitle_item", return_value={"status": "error"}) as notify:
            self.poll()
            row = self.poll()
        notify.assert_called_once_with({"url": "http://jf"}, self.av_id, str(self.video))
        self.assertEqual(row["status"], "completed")
        self.assertFalse(row["error_code"])
        self.assertEqual(self.destination.read_bytes(), self.output.read_bytes())
        self.activation.refresh_jellyfin_library.assert_not_called()

    def test_activation_refreshes_indexed_subtitles_after_sidecar_cleanup(self):
        config = {"url": "http://jf", "api_key": "test"}
        self.activation.services.system_settings.return_value.get.return_value = {"jellyfin": config}
        with patch("app.controller.postprocessing.activation.refresh_subtitle_item",
                   return_value={"status": "ok", "item_id": "published"}) as refresh:
            result = self.activation._refresh_product(self.av_id, str(self.video), subtitles=True, sources_changed=False)
        refresh.assert_called_once_with(config, self.av_id, str(self.video), existing_only=True)
        self.assertEqual(result["item_id"], "published")
        self.activation.refresh_jellyfin_library.assert_not_called()

    def test_activation_preserves_discovery_on_missing_item_error_or_removed_source(self):
        config = {"url": "http://jf", "api_key": "test"}
        self.activation.services.system_settings.return_value.get.return_value = {"jellyfin": config}
        scan = self.activation.refresh_jellyfin_library
        scan.return_value = {"status": "ok", "message": "discovery"}
        for status, captions, removed in (("not_indexed", True, False), ("error", True, False),
                                          ("ok", True, True), ("ok", False, False)):
            with (self.subTest(status=status, captions=captions, removed=removed),
                  patch("app.controller.postprocessing.activation.refresh_subtitle_item",
                        return_value={"status": status}) as refresh):
                scan.reset_mock()
                result = self.activation._refresh_product(self.av_id, str(self.video), subtitles=captions,
                                                          sources_changed=removed)
                self.assertEqual(result, scan.return_value)
                scan.assert_called_once_with(config)
                self.assertEqual(refresh.called, captions)

    def test_repair_obeys_worker_limit_without_changing_completed_video(self):
        self.post.update_settings({"max_concurrency": 1})
        self.post.create_task(av_id="other", task_type="subscription", status="transcoding")
        with self.assertRaises(HTTPException) as raised:
            self.retry()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.post.get_task(self.id)["status"], "completed")
        self.compute.post.assert_not_called()

    def test_same_path_new_version_during_validation_is_not_marked(self):
        attempt = self.retry()
        self.assertEqual(attempt["data"]["subtitle_repair_target"]["version_id"], self.version["id"])

        def replace_video(*args, **kwargs):
            self.post.update_version(self.version["id"], status="superseded")
            self.add_version(self.video)
            return {"ok": True}

        self.validate.side_effect = replace_video
        self.poll()
        self.assert_preserved("subtitle_version_changed")
        self.assertFalse(self.post.active_version(self.av_id)["has_chinese_subtitle"])
        self.assertEqual(set(self.root.glob("*.srt")), {self.destination, self.output})

    def test_switched_before_submission_blocks_dispatch_even_at_same_path(self):
        self.post.update_version(self.version["id"], status="superseded")
        self.add_version(self.video)
        with self.assertRaises(HTTPException) as error:
            self.retry()
        self.assertEqual(error.exception.status_code, 409)
        self.compute.post.assert_not_called()
        self.assert_preserved("subtitle_failed")

    def test_legacy_worker_cannot_overwrite_managed_subtitle(self):
        self.compute.status.return_value = {"online": True}
        with self.assertRaises(HTTPException) as error:
            self.retry()
        self.assertEqual(error.exception.status_code, 409)
        self.compute.post.assert_not_called()
        self.assert_preserved("subtitle_failed")

    def test_changed_path_on_same_version_rejects_late_result(self):
        self.retry()
        self.post.update_version(self.version["id"], path=str(self.root / "B.mkv"))
        self.poll()
        self.fetch.assert_not_called()
        self.assert_preserved("subtitle_version_changed")

    def test_cancel_during_validation_prevents_publication(self):
        self.retry()

        def cancel(*args, **kwargs):
            self.api.api_cancel_postprocess_task(self.id)
            return {"ok": True}

        self.validate.side_effect = cancel
        self.poll()
        self.assert_preserved("subtitle_cancelled")
        self.compute.post.assert_called_with("/api/subtitle/jobs/retry/cancel", {}, timeout=5)
        self.api.wash_requests.sync_wash_status_for_postprocess_task.assert_not_called()

    def test_cancel_before_dispatch_response_cancels_late_worker_job(self):
        def dispatch(path, payload, **kwargs):
            if path.endswith("/retry"):
                self.api.api_cancel_postprocess_task(self.id)
                return {"job": {"id": "late"}}
            return {"status": "cancelled"}

        self.compute.post.side_effect = dispatch
        with self.assertRaises(HTTPException) as error:
            self.retry()
        self.assertEqual(error.exception.status_code, 409)
        self.compute.post.assert_called_with("/api/subtitle/jobs/late/cancel", {}, timeout=5)
        self.assert_preserved("subtitle_cancelled")

    def test_duplicate_submission_offline_cancel_and_late_result(self):
        original = self.retry()
        with self.assertRaises(HTTPException):
            self.retry()
        self.compute.post.assert_called_once()
        self.compute.post.side_effect = TimeoutError()
        result = self.api.api_cancel_postprocess_task(self.id)
        self.assertFalse(result["worker_cancel_confirmed"])
        self.assert_preserved("subtitle_cancelled")
        self.compute.post.side_effect = None
        self.compute.post.return_value = {"job": {"id": "new"}}
        self.retry()
        result = self.activation.finish_postprocess_subtitle_repair(original, self.completed)
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(self.post.get_task(self.id)["data"]["subtitle_job_id"], "new")
        self.validate.assert_not_called()

    def test_worker_cancellation_and_missing_job_never_activate_video(self):
        for job, code in [
            ({"id": "retry", "status": "cancelled"}, "subtitle_cancelled"),
            (None, "subtitle_job_not_found"),
            (HTTPException(status_code=404, detail="missing"), "subtitle_job_not_found"),
            ({"id": "retry", "status": "failed"}, "subtitle_failed"),
            ({"id": "retry", "status": "completed", "original_srt": str(self.output)}, "subtitle_output_missing"),
        ]:
            with self.subTest(code=code):
                self.retry()
                self.fetch.side_effect = [job]
                self.poll()
                self.assert_preserved(code)
        self.assertEqual(len(self.post.list_versions(self.av_id)), 1)

    def test_abandoned_dispatch_eventually_leaves_processing(self):
        self.retry()
        self.post.update_task(self.id, data={"subtitle_job_id": ""})
        self.assertEqual(self.poll()["status"], "subtitle_processing")
        self.post.update_task(self.id, data={"subtitle_repair_started": 0})
        self.poll()
        self.fetch.assert_not_called()
        self.assert_preserved("subtitle_job_missing")

    def test_temporary_outage_then_recovery_preserves_other_warnings(self):
        self.post.update_task(self.id, error_code="subtitle_failed;source_trash_failed", data={
            "source_trash_failure": {"error_code": "source_trash_failed", "message": "source retained"},
            "qb_state": "missingFiles",
        })
        attempt = self.retry()
        self.assertEqual(task_center_postprocess_status_key(attempt), "translating")
        self.fetch.side_effect = [TimeoutError(), {"id": "retry", "status": "translating"}, self.completed]
        self.assertEqual(self.poll()["data"]["subtitle_poll_errors"], 1)
        self.assertEqual(self.poll()["data"]["subtitle_poll_errors"], 0)
        task = self.poll()
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["error_code"], "source_trash_failed")
        self.assertEqual(task["error_message"], "source retained")
        self.assertTrue(self.post.get_version(self.version["id"])["has_chinese_subtitle"])
        self.assertEqual(self.destination.read_bytes(), self.output.read_bytes())
        result = self.activation.finish_postprocess_subtitle_repair(attempt, self.completed)
        self.assertEqual(result["status"], "ignored")
        self.validate.assert_called_once()

    def test_repeated_outage_releases_queue_slot_and_allows_retry(self):
        self.retry()
        self.fetch.side_effect = HTTPException(status_code=502, detail="offline")
        for _ in range(POLL_ERROR_LIMIT):
            self.poll()
        self.assert_preserved("subtitle_poll_failed")
        self.retry()
        self.compute.post.assert_called_with("/api/subtitle/jobs/source/retry", {
            "translate_backend": "google", "subtitle_repair_only": True,
        })

    def test_failed_dispatch_can_be_retried_without_video_processing(self):
        self.compute.post.side_effect = HTTPException(status_code=502, detail="offline")
        with self.assertRaises(HTTPException):
            self.retry()
        self.assert_preserved("subtitle_failed")
        self.compute.post.side_effect = None
        self.assertEqual(self.retry()["status"], "subtitle_processing")

    def test_validation_failure_and_copy_failure_keep_previous_file(self):
        self.validate.return_value = {"ok": False, "reason": "invalid SRT"}
        self.retry()
        self.poll()
        self.assert_preserved("subtitle_validation_failed")
        self.validate.return_value = {"ok": True}
        self.retry()
        with patch("app.controller.postprocessing.repairs.os.replace", side_effect=PermissionError()):
            self.poll()
        self.assert_preserved("subtitle_copy_failed")

    def test_video_removed_or_validator_raises_during_repair(self):
        self.validate.side_effect = RuntimeError("probe failed")
        self.retry()
        self.poll()
        self.assert_preserved("subtitle_validation_failed")

        def move_video(*args, **kwargs):
            self.video.rename(self.root / "moved.mkv")
            return {"ok": True}

        self.validate.side_effect = move_video
        self.retry()
        self.poll()
        self.assertEqual(self.post.get_task(self.id)["error_code"], "subtitle_output_missing")
        self.assertFalse(self.post.active_version(self.av_id)["has_chinese_subtitle"])
        self.assertEqual(self.destination.read_bytes(), b"previous")

    def test_end_to_end_repair_only_publishes_after_validating_worker_output(self):
        from app.controller.postprocessing.validation import MediaValidation

        engine = SubtitleService(SubtitleSettings(data_dir=self.root, allowed_media_dirs=[self.root], max_workers=0))
        self.addCleanup(engine.close, timeout=2)
        original = self.root / "A.ja.srt"
        original.write_text("1\n00:00:00,000 --> 00:00:01,000\n原文\n", encoding="utf-8")
        engine.jobs["source"] = SubtitleJob(
            id="source", status="failed", video_path=str(self.video), output_dir=str(self.root),
            original_srt=str(original), source_language="ja", target_language="zh", model="turbo", translate=True,
        )
        runtime = Mock()
        runtime.get_subtitle_service.return_value = engine
        worker = SubtitleJobs(runtime, Mock())

        def submit(path, payload):
            request = Mock(headers={"content-type": "application/json"})
            request.json = AsyncMock(return_value=payload)
            return asyncio.run(worker.api_retry_subtitle_job("source", request))

        def translate(segments, *args, **kwargs):
            segments[0].translated_text = "补做的中文字幕"

        self.compute.post.side_effect = submit
        self.validate.side_effect = MediaValidation(lambda path: 1.0, Mock()).validate_subtitle_output
        self.fetch.side_effect = lambda job_id: job_payload(engine.get_job(job_id))
        with patch("app.controller.subtitles.jobs.remote.backend_url", return_value=""), patch.object(engine.translation_queue, "put"):
            task = self.retry()
        with patch.object(engine, "_translate_segments", side_effect=translate):
            engine._run_translation_job(task["data"]["subtitle_job_id"])
        self.assertEqual(self.destination.read_bytes(), b"previous")
        self.assertEqual(self.poll()["error_code"], "")
        self.assertIn("补做的中文字幕", self.destination.read_text(encoding="utf-8"))
        self.assertIn("补做的中文字幕", self.destination.with_suffix(".vtt").read_text(encoding="utf-8"))
        self.assertTrue(self.post.active_version(self.av_id)["has_chinese_subtitle"])
        self.assertEqual(self.video.read_bytes(), b"original")

    def test_failed_srt_publication_restores_companion(self):
        vtt = self.destination.with_suffix(".vtt")
        vtt.write_bytes(b"old companion")
        self.retry()
        replace = os.replace

        def fail_srt(source, target):
            if Path(target) == self.destination:
                raise PermissionError("destination busy")
            replace(source, target)

        with patch("app.controller.postprocessing.repairs.os.replace", side_effect=fail_srt):
            self.poll()
        self.assert_preserved("subtitle_copy_failed")
        self.assertEqual(vtt.read_bytes(), b"old companion")

    def test_unrelated_worker_callbacks_do_not_enter_video_activation(self):
        self.retry()
        request = Mock(headers={"content-type": "application/json"})
        request.json = AsyncMock(return_value={"job_id": "transcode", "status": "failed"})
        result = asyncio.run(self.api.api_postprocess_worker_done(self.id, request))
        self.assertEqual(result["status"], "ignored")
        apply_local_result(self.post, self.id, {"status": "worker_done"}, self.api.validate_and_activate_postprocess_task)
        self.api.validate_and_activate_postprocess_task.assert_not_called()
        self.assertEqual(self.post.get_task(self.id)["status"], "subtitle_processing")

    def test_explicit_recognition_uses_only_active_video_and_private_directory(self):
        from app.controller.postprocessing.task_center import task_center_item

        with self.assertRaises(HTTPException):
            self.api.api_recognize_subtitles(self.id)
        task = self.post.update_task(self.id, data={"subtitle_status": {"id": "source", "status": "failed"}})
        self.assertTrue(task_center_item("postprocess", task)["retry_recognition"])
        self.compute.subtitle_defaults.return_value = {"translate_backend": "ollama", "translate": True}
        response = self.api.api_recognize_subtitles(self.id)
        self.assertFalse(response["translation_only"])
        path, payload = self.compute.post.call_args.args
        self.assertEqual(path, "/api/subtitle/jobs")
        self.assertEqual(Path(payload["video_path"]), self.video)
        self.assertEqual(Path(payload["output_dir"]).parent, self.root / ".moviemuse-repairs")
        self.assertEqual(response["task"]["data"]["subtitle_retry_source_job_id"], "retry")
        with self.assertRaises(HTTPException):
            self.api.api_recognize_subtitles(self.id)
        self.assertEqual(self.compute.post.call_count, 1)
        self.assertEqual(self.poll()["error_code"], "")
        self.assertEqual(self.post.active_version(self.av_id)["id"], self.version["id"])
        self.assertEqual(self.video.read_bytes(), b"original")

    def test_repair_does_not_replay_old_subscription_or_wash_completion(self):
        services = self.api.services
        store = services.subscriptions.return_value
        store.get_subscribed_av.return_value = [{"id": self.av_id, "wash": {"status": "requested", "task_id": "new"}}]
        library = SubscriptionLibrary(services, Mock())
        wash = WashRequests(services, library, self.compute)
        self.retry()
        self.poll()
        self.assertEqual(wash.sync_completed_wash_postprocess_tasks()["synced"], [])
        store.update_av_wash.assert_not_called()
        task = self.post.get_task(self.id)
        library.sync_subscription_task_state({**task, "task_type": "subscription"})
        store.update_av_download.assert_not_called()

    def test_controller_restart_resumes_polling_only_the_persisted_job(self):
        self.retry()
        self.api.services.postprocess.return_value = PostprocessService(self.root)
        self.fetch.side_effect = [{"id": "other", "status": "completed"}, self.completed]
        self.assertEqual(self.poll()["status"], "subtitle_processing")
        self.assertEqual(self.destination.read_text(encoding="utf-8"), "previous")
        self.assertEqual(self.poll()["status"], "completed")
        self.assertEqual(self.destination.read_bytes(), self.output.read_bytes())
        self.compute.post.assert_called_once()

    def test_local_cancellation_targets_only_the_new_subtitle_job(self):
        self.compute.backend_url.return_value = ""
        service = self.compute.subtitles.return_value
        service.retry_job.return_value = {"id": "local", "status": "queued"}
        self.retry()
        service.retry_job.assert_called_once_with("source", translate_backend="google", subtitle_repair_only=True)
        self.api.api_cancel_postprocess_task(self.id)
        service.cancel_job.assert_called_once_with("local")
        self.assert_preserved("subtitle_cancelled")

    @patch("app.controller.subtitles.jobs.remote.backend_url", return_value="")
    def test_worker_retry_endpoint_propagates_isolation_flag(self, _):
        runtime = Mock()
        engine = runtime.get_subtitle_service.return_value
        engine.retry_job.return_value = {"id": "new", "status": "queued"}
        request = Mock(headers={"content-type": "application/json"})
        request.json = AsyncMock(return_value={"translate_backend": "google", "subtitle_repair_only": True})
        result = asyncio.run(SubtitleJobs(runtime, Mock()).api_retry_subtitle_job("source", request))
        engine.retry_job.assert_called_once_with("source", translate_backend="google", subtitle_repair_only=True)
        self.assertEqual(result["job"]["id"], "new")
