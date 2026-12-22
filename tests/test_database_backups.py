"""Controller recovery exercises only stopped databases in temporary directories."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.controller import database_backups as backups
from app.controller.postprocess_service import PostprocessService
from app.controller.subscription_service import SubscriptionService
from app.shared.sqlite_snapshots import generations


class ControllerSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.post = PostprocessService(self.root)
        self.sub = SubscriptionService(self.root)
        self.path = self.post.db_file
        self.task = self.post.create_task(av_id="T-1", task_type="subscription", status="sent_to_worker")
        self.post.update_settings({"worker_auto_run": True})
        self.files = generations(self.path)

    def test_snapshot_includes_wal_and_restore_disables_automatic_actions(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint=0")
            self.sub.subscribe_av({"id": "test", "title": "Movie"})
            for i in range(4):
                self.post.update_task(self.task["id"], data={"generation": i})
                backups.backup_if_due(self.path, force=True)
        self.assertEqual(backups.backup_status(self.path)["backup_count"], 3)
        with self.assertRaises(ValueError):
            backups.restore_offline(self.root)
        self.path.write_bytes(b"damaged primary")
        self.files[0].write_bytes(b"damaged latest")
        with self.assertRaises(sqlite3.DatabaseError):
            backups.check_before_start(self.root)
        self.assertEqual(backups.restore_offline(self.root), self.files[1])
        backups.check_before_start(self.root)
        post = PostprocessService(self.root)
        sub = SubscriptionService(self.root)
        restored = post.get_task(self.task["id"])
        self.assertEqual(restored["data"]["generation"], 2)
        self.assertEqual(restored["error_code"], "controller_interrupted")
        self.assertFalse(sub.get_settings()["poll_enabled"])
        self.assertFalse(post.get_settings()["worker_auto_run"])
        self.assertTrue(sub.get_subscribed_av())
        self.assertEqual(next(self.root.glob("*.corrupt")).read_bytes(), b"damaged primary")

    def test_restored_subtitle_repair_never_retries_video_pipeline(self):
        self.post.update_task(self.task["id"], status="subtitle_processing",
                              data={"subtitle_repair_only": True, "subtitle_job_id": "job"})
        backups.backup_if_due(self.path)
        self.path.unlink()
        backups.restore_offline(self.root)
        task = PostprocessService(self.root).get_task(self.task["id"])
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["error_code"], "subtitle_poll_failed")
        self.assertFalse(task["data"]["subtitle_repair_only"])

    def test_failed_install_restores_original_and_removes_temp(self):
        backups.backup_if_due(self.path)
        self.path.write_bytes(b"corrupt primary")
        with patch.object(backups.snapshots.os, "replace", side_effect=OSError("read-only")):
            with self.assertRaises(OSError):
                backups.restore_offline(self.root)
        self.assertEqual(self.path.read_bytes(), b"corrupt primary")
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_bad_or_missing_backup_never_replaces_controller_data(self):
        self.path.write_bytes(b"damaged")
        self.files[0].write_bytes(b"also damaged")
        with self.assertRaises(ValueError):
            backups.restore_offline(self.root)
        self.assertEqual(self.path.read_bytes(), b"damaged")
        self.path.unlink()
        with self.assertRaises(sqlite3.DatabaseError):
            backups.check_before_start(self.root)
        self.assertFalse(self.path.exists())

    def test_throttle_and_snapshot_failure_leave_valid_snapshot(self):
        backups.backup_if_due(self.path)
        before = self.files[0].read_bytes()
        backups.backup_if_due(self.path)
        self.assertFalse(self.files[1].exists())
        with (patch.object(backups.snapshots, "snapshot", side_effect=OSError("no space")),
              self.assertLogs("app.controller.database_backups")):
            backups.backup_if_due(self.path, force=True)
        self.assertFalse(backups.backup_status(self.path)["backup_ok"])
        self.assertEqual(self.files[0].read_bytes(), before)
        backups.backup_if_due(self.path, force=True)
        self.assertTrue(backups.backup_status(self.path)["backup_ok"])
