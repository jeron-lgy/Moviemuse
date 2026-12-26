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
