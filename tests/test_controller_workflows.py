"""Regression coverage for the assembled subscription and postprocessing services."""

import os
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
