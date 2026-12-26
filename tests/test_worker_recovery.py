"""Controller restart, worker reconciliation and callback races without a running worker."""

import asyncio
import hashlib
from dataclasses import replace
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
from app.shared.compute_protocol import advertisement, incompatibility, negotiate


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

    def task(self, status="sent_to_worker", *, av_id="TEST-001", **data):
        task = self.post.create_task(av_id=av_id, task_type="subscription", status=status, data=data)
        self.post.update_task(task["id"], input_path=str(self.root / "in.mp4"), output_path=str(self.output))
        return task["id"]

    @staticmethod
    def snapshot(*jobs):
        return {"online": True, "transcode_jobs": {"items": list(jobs), "total": len(jobs)}}

    def callback(self, task_id, **payload):
        request = Mock(headers={"content-type": "application/json"}, json=AsyncMock(return_value=payload))
        return asyncio.run(self.api.api_postprocess_worker_done(task_id, request))

    def dispatch_bound(self):
        (self.root / "in.mp4").write_bytes(b"original media")
        self.post.update_settings({"auto_transcode_enabled": True, "auto_subtitle_enabled": False})
        self.compute.status.return_value = {**self.snapshot(), "worker_id": "A"}
        task_id = self.task("dispatching")

        def accept(path, payload, timeout):
            self.assertEqual(payload["worker_id"], "A")
            data = self.post.get_task(task_id)["data"]
            self.assertEqual(data["worker_id"], "A")
            token = payload["callback_token"]
            self.assertTrue(token)
            self.assertNotIn(token, str(data))
            self.assertEqual(data["callback_token_hash"], hashlib.sha256(token.encode()).hexdigest())
            return {"status": "queued", "job_id": payload["job_id"], "worker_id": "A"}

        self.compute.post.side_effect = accept
        self.dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        self.compute.post.reset_mock(side_effect=True)
        return task_id, self.post.get_task(task_id)["data"]["worker_job_id"]

    def test_negotiation_allows_version_overlap_and_rejects_partial_metadata(self):
        self.assertEqual(negotiate({"worker_id": "legacy"}), {})
        node = {**advertisement(), "worker_id": "A", "protocol_version": 3}
        self.assertEqual(negotiate(node), {"protocol_version": 1})
        for invalid in ({"protocol_min_version": 2}, {"protocol_version": True}, {"worker_id": ""},
                        {"capabilities": {}}, {"capabilities": ["worker_id"]}, {"protocol_min_version": "1"}):
            with self.assertRaises(HTTPException):
                negotiate({**node, **invalid})
        node["capabilities"].remove("storage_review")
        self.assertFalse(incompatibility(node))
        self.assertTrue(incompatibility(node, "storage_review"))
        self.compute.status.return_value = node
        report = self.api.api_storage_report()
        self.assertIn("storage_review", report["warning"])
        self.compute.get.assert_not_called()

    def test_moved_publication_recovery_checks_digest_before_activation(self):
        for n,content in enumerate((b"right",b"wrong")):
            task_id = self.task(av_id=f"TEST-00{n+1}",worker_id="A",worker_job_id="J"+str(n),
                          instant_play=dict(owner="owner",source=str(self.root/"in.mp4")),
                          worker_payload=dict(console_input_path=str(self.root/"in.mp4"),
                                              console_output_path=str(self.output),output_path=str(self.output)))
            self.output.write_bytes(content)
            receipt=dict(status="failed",id="J"+str(n),task_id=task_id,worker_id="A",target_codec="av1",
                         output_path=str(self.output),output_sha256=hashlib.sha256(b"right").hexdigest(),
                         publication_recheck=True,error_code="worker_output_unconfirmed")
            self.activate.reset_mock()
            self.recovery.recover_finished_worker_jobs(dict(self.snapshot(receipt),worker_id="A"))
            self.assertEqual(self.activate.call_count,int(n==0))
            current=self.post.get_task(task_id)
            self.assertEqual(current["status"],"failed" if n else "worker_done")
            self.assertEqual(current["data"]["worker_done"]["recovered_by"],"publication_recheck")

    def test_protocol_mismatch_holds_queue_and_does_not_confirm_absence(self):
        self.post.update_settings({"auto_transcode_enabled": True})
        new = self.task("ready_to_run", av_id="TEST-002")
        active = self.task(worker_job_id="in-flight", worker_id="A", worker_protocol=1,
                           worker_sync={"state": "missing", "since": 1})
        status = {**self.snapshot(), **advertisement(), "worker_id": "A", "protocol_version": 2, "protocol_min_version": 2}
        self.compute.status.return_value = status
        result = self.recovery.task_queue.api_run_postprocess_task(new)
        self.assertEqual(result["reason"], "worker_incompatible")
        self.assertEqual(self.post.get_task(new)["status"], "waiting_worker")
        self.recovery.sync_worker(status)
        self.assertEqual(self.post.get_task(active)["status"], "sent_to_worker")
        self.assertEqual(self.post.get_task(active)["data"]["worker_sync"]["state"], "incompatible")
        self.recovery.sync_worker({**self.snapshot(), "worker_id": "A"})
        self.assertEqual(self.post.get_task(active)["status"], "sent_to_worker")
        self.api.api_cancel_postprocess_task(active)
        self.compute.post.assert_not_called()

    def test_negotiated_job_pins_version_until_valid_receipt(self):
        (self.root / "in.mp4").write_bytes(b"movie")
        self.post.update_settings({"auto_transcode_enabled": True})
        self.compute.status.return_value = {**self.snapshot(), **advertisement(), "worker_id": "A"}
        task_id = self.task("dispatching")
        def accept(path, payload, timeout):
            self.assertEqual(payload["protocol_version"], 1)
            self.assertEqual(self.post.get_task(task_id)["data"]["worker_protocol"], 1)
            return {"status": "queued", "job_id": payload["job_id"], "worker_id": "A", "protocol_version": 2}
        self.compute.post.side_effect = accept
        result = self.dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        self.assertEqual(result["reason"], "worker_ack_pending")
        job_id = self.post.get_task(task_id)["data"]["worker_job_id"]
        for extra in ({}, {"protocol_version": 2}, {"protocol_version": True}):
            result = self.callback(task_id, worker_id="A", job_id=job_id, status="failed", **extra)
            self.assertEqual(result["status"], "ignored")
        self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")
        self.output.write_bytes(b"verified")
        self.assertEqual(self.callback(task_id, job_id=job_id, worker_id="A", protocol_version=1, status="worker_done",
                                       output_path=str(self.output), output_sha256=hashlib.sha256(b"verified").hexdigest())["status"],
                         "completed")
        self.activate.assert_called_once()
        self.compute.post.assert_called_once()

    def test_early_disk_rejection_never_returns_to_automatic_queue(self):
        (self.root / "in.mp4").write_bytes(b"source")
        self.post.update_settings({"auto_transcode_enabled": True})
        self.compute.status.return_value = {**self.snapshot(), **advertisement(), "worker_id": "A"}
        task_id = self.task("ready_to_run")
        self.compute.post.side_effect = lambda path, payload, timeout: {
            "status": "failed", "job_id": payload["job_id"], "worker_id": "A", "protocol_version": 1,
            "job": {"error": "空间不足", "error_code": "disk_space_low"}}
        result = self.recovery.task_queue.api_run_postprocess_task(task_id)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.post.get_task(task_id)["error_code"], "disk_space_low")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.assertEqual(self.recovery.task_queue.api_run_postprocess_task(task_id)["status"], "skipped")
        self.compute.post.assert_called_once()

    def test_wrong_protocol_full_inventory_is_not_authoritative(self):
        node = {**advertisement(), "online": True, "worker_id": "A", "transcode_jobs": {"items": [], "total": 2}}
        task_id = self.task(worker_job_id="job", worker_id="A", worker_protocol=1,
                            worker_sync={"state": "missing", "since": 1})
        self.compute.get_safe.return_value = ({"protocol_version": 2, "worker_id": "A", "jobs": [], "total": 0}, None)
        self.recovery.sync_worker(node)
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "unconfirmed")

    def test_device_switch_does_not_requeue_and_original_callback_is_accepted(self):
        task_id, job_id = self.dispatch_bound()
        self.compute.backend_url.return_value = "http://other.test"
        for now in (1000, 1120):
            with patch("time.time", return_value=now):
                self.recovery.sync_worker({**self.snapshot(), "worker_id": "B"})
        task = self.post.get_task(task_id)
        self.assertEqual(task["status"], "sent_to_worker")
        self.assertEqual(task["data"]["worker_sync"]["state"], "worker_changed")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 1)
        self.output.write_bytes(b"movie")
        result = dict(job_id=job_id, status="worker_done", output_path=str(self.output),
                      output_sha256=hashlib.sha256(b"movie").hexdigest())
        for device in ("", "B"):
            self.assertEqual(self.callback(task_id, **result, worker_id=device)["status"], "ignored")
        self.activate.assert_not_called()
        self.assertEqual(self.callback(task_id, **result, worker_id="A")["status"], "completed")
        self.activate.assert_called_once()
        self.compute.post.assert_not_called()

    def test_wrong_device_cannot_cancel_or_confirm_even_with_empty_inventory(self):
        task_id, job_id = self.dispatch_bound()
        other = {**self.snapshot(), "worker_id": "B"}
        self.compute.status.return_value = other
        self.api.api_cancel_postprocess_task(task_id)
        self.recovery.sync_worker(other)
        self.compute.post.assert_not_called()
        self.assertEqual(self.post.get_task(task_id)["status"], "cancel_pending")
        self.post.update_task(task_id, data={"worker_sync": {"state": "cancel_review", "attempt": job_id}})
        with self.assertRaises(HTTPException):
            self.api.api_confirm_transcode_stopped(task_id, {"job_id": job_id, "confirmed": True})
        self.compute.post.return_value = dict(status="cancelled", job_id=job_id, task_id=task_id, worker_id="A")
        self.recovery.sync_worker({**self.snapshot(), "worker_id": "A"})
        self.assertEqual(self.compute.post.call_args.args[1]["worker_id"], "A")
        self.assertEqual(self.post.get_task(task_id)["status"], "ignored")

    def test_fallback_inventory_must_belong_to_same_device(self):
        task_id, job_id = self.dispatch_bound()
        self.compute.get_safe.return_value = ({"worker_id": "B", "jobs": [], "total": 0}, None)
        status = {"worker_id": "A", "online": True, "transcode_jobs": {"items": [], "total": 1}}
        self.post.update_task(task_id, data={"worker_sync": {"state": "missing", "since": 1}})
        self.recovery.sync_worker(status)
        self.assertEqual(self.post.get_task(task_id)["data"]["worker_sync"]["state"], "unconfirmed")
        # New URL, same device. Both a status and its detailed inventory identify A.
        self.compute.backend_url.return_value = "http://new-address.test"
        self.compute.get_safe.return_value = ({"worker_id": "A", "total": 1,
                                               "jobs": [{"id": job_id, "task_id": task_id, "status": "running"}]}, None)
        self.recovery.sync_worker(status)
        self.assertEqual(self.post.get_task(task_id)["status"], "transcoding")

    def test_legacy_dispatch_pins_endpoint_without_persisting_credentials(self):
        self.post.update_settings({"auto_transcode_enabled": True})
        task_id = self.task("dispatching")
        self.compute.backend_url.return_value = "http://very-secret@original.test"
        self.compute.post.side_effect = lambda path, payload, timeout: {"job_id": payload["job_id"], "status": "queued"}
        self.dispatch.dispatch_postprocess_task(self.post.get_task(task_id))
        self.assertNotIn("very-secret", str(self.post.get_task(task_id)))
        self.compute.backend_url.return_value = "http://other.test"
        self.post.update_task(task_id, data={"worker_sync": {"state": "missing", "since": 1}})
        self.recovery.sync_worker(self.snapshot())
        self.assertEqual(self.post.get_task(task_id)["status"], "sent_to_worker")

    def test_worker_changed_does_not_turn_subtitle_into_missing(self):
        task_id = self.task("subtitle_processing", subtitle_job_id="s", subtitle_worker_id="A")
        self.recovery.poll_subtitles({**self.snapshot(), "worker_id": "B"})
        self.compute.get.assert_not_called()
        self.assertEqual(self.post.get_task(task_id)["status"], "subtitle_processing")
        self.compute.get.return_value = {"worker_id": "A", "id": "s", "status": "running"}
        self.recovery.poll_subtitles({**self.snapshot(), "worker_id": "A"})
        self.assertEqual(self.post.get_task(task_id)["data"]["subtitle_status"]["id"], "s")

    def test_same_size_same_timestamp_wrong_content_rejected_on_worker_recovery(self):
        task_id, job_id = self.dispatch_bound()
        original = b"A" * 9000
        self.output.write_bytes(original)
        before = self.output.stat()
        self.output.write_bytes(b"B" * len(original))
        os.utime(self.output, ns=(before.st_atime_ns, before.st_mtime_ns))
        job = dict(id=job_id, task_id=task_id, status="worker_done", output_path=str(self.output),
                   output_sha256=hashlib.sha256(original).hexdigest())
        self.recovery.sync_worker({**self.snapshot(job), "worker_id": "A"})
        self.activate.assert_not_called()
        self.assertEqual(self.post.get_task(task_id)["error_code"], "worker_output_unconfirmed")
        self.assertEqual(self.recovery.active_postprocess_worker_count(), 0)
        self.assertEqual((self.root / "in.mp4").read_bytes(), b"original media")
        self.assertIsNone(self.post.active_version("TEST-001"))
        self.compute.get.return_value = {}
        item, = self.api.api_storage_report()["products"]
        result = self.api.api_storage_action(dict(scope="controller", task_id=task_id, job_id=job_id, action="verify",
                                                  artifact_id=item["artifact_id"], stamp=item["output"]["stamp"]))
        self.assertIn("不一致", result["reason"])

    def test_missing_digest_and_different_path_are_not_accepted_even_on_restart(self):
        task_id, job_id = self.dispatch_bound()
        self.output.write_bytes(b"movie")
        result = self.callback(task_id, worker_id="A", job_id=job_id, status="worker_done", output_path=str(self.output))
        self.assertEqual(result["status"], "failed")
        other = self.root / "different.mp4"
        other.write_bytes(b"movie")
        self.post.update_task(task_id, status="worker_done", data={"worker_done": {
            "job_id": job_id, "worker_id": "A", "status": "worker_done", "console_output_path": str(other),
            "output_sha256": hashlib.sha256(b"movie").hexdigest()}})
        self.recovery.recover_on_startup()
        self.activate.assert_not_called()
        self.assertEqual(self.post.get_task(task_id)["status"], "failed")
        request = Mock(headers={"content-type": "application/json"}, json=AsyncMock(return_value={"output_path": str(other)}))
        with self.assertRaises(HTTPException):
            asyncio.run(self.api.api_validate_postprocess_task(task_id, request))

    def test_change_during_validation_stops_activation_and_cleanup(self):
        task_id, job_id = self.dispatch_bound()
        self.output.write_bytes(b"movie")
        def validate(path, **kwargs):
            self.output.write_bytes(b"replaced")
            return {"ok": True, "path": path}
        activation = replace(self.activation, validate_video_output=validate)
        self.api = replace(self.api, validate_and_activate_postprocess_task=activation.validate_and_activate_postprocess_task)
        with patch("app.controller.postprocessing.activation.move_postprocess_source_to_trash") as move:
            result = self.callback(task_id, worker_id="A", job_id=job_id, status="worker_done",
                                   output_path=str(self.output), output_sha256=hashlib.sha256(b"movie").hexdigest())
        move.assert_not_called()
        self.assertEqual(result["reason"], "worker_output_unconfirmed")
        self.assertIsNone(self.post.active_version("TEST-001"))

    def activate_with_digest(self, task_id, job_id):
        self.output.write_bytes(b"movie")
        self.activation.media_products.record_postprocess_metadata_sidecars.return_value = {}
        self.activation.validate_video_output.return_value = {"ok": True, "path": str(self.output)}
        self.activation.refresh_jellyfin_library.return_value = {"status": "skipped"}
        self.api = replace(self.api, validate_and_activate_postprocess_task=self.activation.validate_and_activate_postprocess_task)
        return self.callback(task_id, worker_id="A", job_id=job_id, status="worker_done",
                             output_path=str(self.output), output_sha256=hashlib.sha256(b"movie").hexdigest())

    def test_verified_output_activates_and_allows_normal_cleanup(self):
        task_id, job_id = self.dispatch_bound()
        with patch("app.controller.postprocessing.activation.move_postprocess_source_to_trash", return_value=None) as move:
            result = self.activate_with_digest(task_id, job_id)
        self.assertEqual(result["status"], "completed")
        move.assert_called_once()
        version = self.post.active_version("TEST-001")
        self.assertEqual(version["metadata"]["output_sha256"], hashlib.sha256(b"movie").hexdigest())
        self.assertEqual(self.post.review_products(), [])

    def test_replacement_after_activation_blocks_both_cleanup_steps(self):
        task_id, job_id = self.dispatch_bound()
        old = self.post.add_version(av_id="TEST-001", path=str(self.root / "previous.mkv"), status="active",
                                    source_type="subscription")
        self.post.update_task(task_id, supersede_version_id=old["id"])
        activate = self.post.activate_version

        def replace_after_activation(*args, **kwargs):
            result = activate(*args, **kwargs)
            self.output.write_bytes(b"unexpected product")
            return result

        with (patch.object(self.post, "activate_version", side_effect=replace_after_activation),
              patch("app.controller.postprocessing.activation.validate_managed_version_trashable"),
              patch("app.controller.postprocessing.activation.move_managed_version_to_trash") as move_old,
              patch("app.controller.postprocessing.activation.move_postprocess_source_to_trash") as move_source):
            result = self.activate_with_digest(task_id, job_id)
        move_old.assert_not_called()
        move_source.assert_not_called()
        self.assertEqual(result["reason"], "worker_output_unconfirmed")
        self.assertEqual(self.post.get_task(task_id)["status"], "completed")
        self.assertEqual(len(self.post.review_products()), 1)

    def test_replaced_input_is_not_trashed_even_if_output_matches(self):
        task_id, job_id = self.dispatch_bound()
        (self.root / "in.mp4").write_bytes(b"new original")
        with patch("app.controller.postprocessing.activation.move_postprocess_source_to_trash") as move:
            result = self.activate_with_digest(task_id, job_id)
        move.assert_not_called()
        self.assertEqual(result["reason"], "worker_output_unconfirmed")
        self.assertIsNone(self.post.active_version("TEST-001"))

    def test_missing_review_path_is_reserved_across_task_deletion(self):
        task_id = self.task(worker_job_id="old")
        self.post.update_task(task_id, status="failed", error_code="worker_done_output_missing")
        self.api.api_delete_postprocess_task(task_id)
        self.assertFalse(self.output.exists())
        target = self.dispatch.media_products.avoid_output_conflict(str(self.output), "next")
        self.assertNotEqual(Path(target), self.output)

    def test_stale_storage_dialog_cannot_clean_on_another_device(self):
        self.compute.status.return_value = {**self.snapshot(), "worker_id": "B"}
        for device in ("", "A"):
            with self.assertRaises(HTTPException) as error:
                self.api.api_storage_action(dict(scope="worker", action="clean", remote=True,
                                                  worker_id=device, confirmed=True))
            self.assertEqual(error.exception.status_code, 409)
        self.compute.post.assert_not_called()

    def test_product_is_verified_again_after_subtitles(self):
        task_id, job_id = self.dispatch_bound()
        self.post.update_task(task_id, needs_subtitle=True)
        self.post.update_settings({"auto_subtitle_enabled": True})
        self.compute.submit_subtitle.return_value = {"id": "s", "worker_id": "A"}
        self.assertEqual(self.activate_with_digest(task_id, job_id)["status"], "subtitle_processing")
        self.output.write_bytes(b"new movie")
        self.compute.get.return_value = {"id": "s", "worker_id": "A", "status": "failed"}
        self.recovery.poll_subtitles({**self.snapshot(), "worker_id": "A"})
        self.assertEqual(self.post.get_task(task_id)["error_code"], "worker_output_unconfirmed")
        self.assertIsNone(self.post.active_version("TEST-001"))
        self.assertEqual(self.post.review_products()[0]["output_sha256"], hashlib.sha256(b"movie").hexdigest())

    def test_review_import_from_preupgrade_tasks_is_idempotent(self):
        task_id = self.task(worker_job_id="legacy")
        self.output.write_bytes(b"movie")
        self.post.update_task(task_id, status="failed", error_code="worker_done_output_missing")
        with self.post._connect() as db:
            db.execute("DROP TABLE unconfirmed_products")
        post = PostprocessService(self.root)
        product, = post.review_products()
        self.assertEqual(product["job_id"], "legacy")
        self.assertEqual(PostprocessService(self.root).review_products(), [product])

    def test_product_review_survives_retry_delete_restart_and_distinguishes_attempts(self):
        task_id = self.task(worker_job_id="one", worker_id="A")
        self.output.write_bytes(b"media")
        for job_id in ("one", "two"):
            self.post.update_task(task_id, status="failed", error_code="worker_output_unconfirmed",
                                  data={"worker_job_id": job_id})
            self.recovery.task_queue.reset_postprocess_task_for_retry(self.post.get_task(task_id))
        self.assertEqual(len(self.post.review_products()), 2)
        self.post.update_task(task_id, status="ignored")
        self.api.api_delete_postprocess_task(task_id)
        self.services.postprocess.return_value = PostprocessService(self.root)
        self.compute.get.return_value = {}
        first, second = self.api.api_storage_report()["products"]
        payload = dict(task_id=task_id, job_id=first["id"], action="keep", scope="controller", confirmed=True,
                       artifact_id=first["artifact_id"], stamp=first["output"]["stamp"])
        with self.assertRaises(HTTPException):
            self.api.api_storage_action({**payload, "artifact_id": second["artifact_id"]})
        self.assertEqual(self.api.api_storage_action(payload)["status"], "kept")
        self.services.postprocess.return_value = PostprocessService(self.root)
        self.assertEqual(self.api.api_storage_report()["products"], [second])
        with self.assertRaises(HTTPException):
            self.api.api_storage_action(payload)
        self.output.write_bytes(b"new version")
        self.assertEqual(len(self.api.api_storage_report()["products"]), 2)
        self.assertIsNone(self.post.get_task(task_id))
        self.assertIsNone(self.post.active_version("TEST-001"))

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
