"""Exercise the offline release CLI on synthetic controller data only."""

import importlib.util
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app.controller.subscription_service import SubscriptionService
from app.controller.postprocess_service import PostprocessService

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "unraid-frontend" / "offline_backup.py"
spec = importlib.util.spec_from_file_location("offline_backup", SCRIPT)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class OfflineBackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / "original"
        self.backup = self.root / "copy"
        self.destination = self.root / "recovered"
        self.db = self.source / "subscriptions.sqlite3"
        self.config = self.source / "system_settings.json"
        SubscriptionService(self.source).update_settings({"poll_enabled":False})
        self.config.write_text('{"demo":{"enabled":true}}')

    def test_backup_preserves_wal_and_reopens_data_without_mutating_original(self):
        post = PostprocessService(self.source)
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint=0")
            task = post.create_task(av_id="test", task_type="subscription", status="worker_done")
            before = tool.files(self.source)
            tool.create(self.source, self.backup)
            self.assertEqual(tool.verify(self.backup), before)
            tool.restore(self.backup, self.destination)
            self.assertEqual(tool.files(self.destination), before)
            self.assertEqual(tool.files(self.source), before)
        self.assertFalse(SubscriptionService(self.destination).get_settings()["poll_enabled"])
        self.assertEqual(PostprocessService(self.destination).get_task(task["id"])["status"], "worker_done")
        self.assertEqual(self.config.read_bytes(), (self.destination / self.config.name).read_bytes())
        if os.name == "posix":
            self.assertEqual(self.backup.stat().st_mode & 0o077, 0)

    def test_refuses_existing_or_nested_directories(self):
        with self.assertRaises(ValueError):
            tool.create(self.source, self.source / "backup")
        tool.create(self.source, self.backup)
        for path in (self.backup, self.backup / "new", self.source):
            with self.assertRaises(ValueError):
                tool.restore(self.backup, path)
        self.assertTrue(self.db.is_file())

    def test_modified_or_extra_file_never_restored(self):
        tool.create(self.source, self.backup)
        extra = self.backup / "extra"
        extra.write_text("new")
        with self.assertRaises(ValueError):
            tool.restore(self.backup, self.destination)
        extra.unlink()
        (self.backup / "data" / self.config.name).write_text("changed")
        with self.assertRaises(ValueError):
            tool.restore(self.backup, self.destination)
        self.assertFalse(self.destination.exists())

    def test_disk_error_or_corrupt_primary_cannot_publish_backup(self):
        with patch.object(tool.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tool.create(self.source, self.backup)
        self.assertFalse(self.backup.exists())
        self.db.write_bytes(b"corrupted")
        with self.assertRaises(sqlite3.DatabaseError):
            tool.create(self.source, self.backup)
        self.assertFalse(self.backup.exists())

    def test_optional_stopped_container_capture_uses_only_image_id(self):
        info = {"Id":"container", "State":{"Status":"running","Running":True},
                "Mounts":[{"Type":"bind","Destination":"/data","Source":str(self.source)}],
                "Image":"sha256:" + "a" * 64}
        def fake(args, **kwargs):
            if args[1:3] == ["container", "inspect"]:
                return Mock(stdout=json.dumps([info]))
            self.assertEqual(args[:4], ["docker", "image", "save", "--output"])
            self.assertEqual(args[-1], info["Image"])
            Path(args[4]).write_bytes(b"mock")
        with patch.object(tool.subprocess, "run", side_effect=fake):
            with self.assertRaises(ValueError):
                tool.create(self.source, self.backup, container="mm")
            info["State"] = {"Status":"exited", "Running":False}
            with self.assertRaises(ValueError):
                tool.create(self.root, self.backup, container="mm")
            tool.create(self.source, self.backup, container="mm", compose=self.config)
        tool.verify(self.backup)
        self.assertTrue((self.backup / "container.json").is_file())
        (self.backup / "image.tar").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            tool.verify(self.backup)
