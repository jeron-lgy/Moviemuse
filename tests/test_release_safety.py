"""Isolated release rehearsals with no deployed host or live media."""

import hashlib
import io
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app.controller.postprocess_service import PostprocessService
from app.controller.subscription_service import SubscriptionService
from app.controller.system_settings import SystemSettingsService
from app.controller.upgrade import prepare_controller


class ReleaseSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.root), MEDIA_DIRS=str(self.root),
                                     TRASH_DIR=str(self.root / "trash"), COMPUTE_NODE_ONLY="0",
                                     MOVIEMUSE_SAFE_MODE="0", MOVIEMUSE_UPGRADE_APPROVAL="",
                                     MOVIEMUSE_ADMIN_PASSWORD="test-only", SUBTITLE_API_TOKEN="",
                                     SUBTITLE_BACKEND_URL=""))
        self.path = self.root / "subscriptions.sqlite3"
        self.services = Mock()
        self.services.subscriptions.side_effect = lambda: SubscriptionService(self.root)
        self.services.postprocess.side_effect = lambda: PostprocessService(self.root)

    def application(self):
        from app import main
        for name in ("subscription_service", "postprocess_service", "system_settings_service", "app_log_service"):
            self.enterContext(patch.object(main, name, None))
        self.enterContext(patch.object(main.lifecycle, "review", None))
        self.enterContext(patch("app.controller.auth.console_sessions", {}))
        return main

    def test_pre_schema_snapshot_wal_restore_and_one_time_approval(self):
        # Older schemas lack unconfirmed_products, so current-schema snapshots cannot be used.
        SubscriptionService(self.root).update_settings({"poll_enabled": False})
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("INSERT INTO subscription_av VALUES ('T1', ?, 1)", ('{"id":"T1"}',))
            db.commit()
            review = prepare_controller(self.root, self.services)
        self.services.subscriptions.assert_not_called()
        self.services.postprocess.assert_not_called()
        backup = self.root / review["backup"] / self.path.name
        restored = self.root / "restore"
        restored.mkdir()
        shutil.copyfile(backup, restored / self.path.name)
        with closing(sqlite3.connect(restored / self.path.name)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT id FROM subscription_av").fetchone(), ("T1",))
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='unconfirmed_products'").fetchall())
        with patch.dict(os.environ, MOVIEMUSE_UPGRADE_APPROVAL=review["fingerprint"]):
            self.assertIsNone(prepare_controller(self.root, self.services))
        self.assertFalse(SubscriptionService(self.root).get_settings()["poll_enabled"])
        self.assertIsNone(prepare_controller(self.root, self.services))
        self.services.postprocess.assert_called_once()
        self.assertTrue(backup.exists())

    def test_fresh_install_and_forced_review_never_skip_protection(self):
        self.assertIsNone(prepare_controller(self.root, self.services))
        self.assertIsNone(prepare_controller(self.root, self.services))
        with patch.dict(os.environ, MOVIEMUSE_SAFE_MODE="1"):
            review = prepare_controller(self.root, self.services)
            os.environ["MOVIEMUSE_UPGRADE_APPROVAL"] = review["fingerprint"]
            self.assertTrue(prepare_controller(self.root, self.services)["forced"])
        self.services.subscriptions.assert_called_once()
        self.assertEqual(prepare_controller(self.root, self.services)["fingerprint"], review["fingerprint"])
        (self.root / "subscriptions.json").write_text("{}")
        self.path.unlink()
        with self.assertRaises(sqlite3.DatabaseError):
            prepare_controller(self.root, self.services)
        with patch.dict(os.environ, MOVIEMUSE_SAFE_MODE="typo"), self.assertRaises(ValueError):
            prepare_controller(self.root, self.services)

    def test_paused_scheduler_defers_recovery_until_after_backup_and_resume(self):
        main = self.application()
        post = main.get_postprocess_service()
        post.update_settings({"worker_auto_run": False})
        sub = main.get_subscription_service()
        sub.update_settings({"poll_enabled": False})
        stop, recovery = Mock(), Mock()
        stop.is_set.side_effect = [False, False, True]
        calls = []
        recovery.recover_on_startup.side_effect = lambda: calls.append("recover")

        def resume(_):
            if len(calls) == 1:
                post.update_settings({"worker_auto_run": True})

        stop.wait.side_effect = resume
        scheduler = replace(main.subscription_schedule, subscription_poll_stop=stop, task_recovery=recovery)
        with patch("app.controller.subscriptions.schedule.backup_if_due", side_effect=lambda _: calls.append("backup")):
            scheduler.subscription_poll_loop()
        self.assertEqual(calls, ["backup", "backup", "recover"])
        recovery.maintain_worker.assert_not_called()

    def test_changed_db_rejects_stale_approval_and_corrupt_backup_stops_upgrade(self):
        sub = SubscriptionService(self.root)
        first = prepare_controller(self.root, self.services)
        os.environ["MOVIEMUSE_UPGRADE_APPROVAL"] = first["fingerprint"]
        sub.update_settings({"poll_enabled": False})
        second = prepare_controller(self.root, self.services)
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertTrue((self.root / first["backup"] / self.path.name).exists())
        os.environ["MOVIEMUSE_UPGRADE_APPROVAL"] = second["fingerprint"]
        (self.root / second["backup"] / self.path.name).write_bytes(b"bad")
        with self.assertRaises(sqlite3.DatabaseError):
            prepare_controller(self.root, self.services)
        self.services.postprocess.assert_not_called()

    def test_no_migration_on_snapshot_failure(self):
        SubscriptionService(self.root)
        for target in ("check_space", "sqlite_snapshots.snapshot"):
            with patch("app.controller.upgrade." + target, side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    prepare_controller(self.root, self.services)
        self.services.subscriptions.assert_not_called()
        self.services.postprocess.assert_not_called()

    def test_partial_task_table_review_does_not_migrate_before_approval(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE postprocess_tasks (id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO postprocess_tasks VALUES ('legacy')")
        review = prepare_controller(self.root, self.services)
        self.assertEqual(review["pending"], [{"id":"legacy", "status":"unknown"}])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(postprocess_tasks)")], ["id"])

    def test_legacy_json_review(self):
        legacy = self.root / "subscriptions.json"
        legacy.write_text('{"settings":{"poll_enabled":false}}')
        review = prepare_controller(self.root, self.services)
        self.assertEqual((self.root / review["backup"] / legacy.name).read_bytes(), legacy.read_bytes())
        self.assertFalse(self.path.exists())
        os.environ["MOVIEMUSE_UPGRADE_APPROVAL"] = review["fingerprint"]
        self.assertIsNone(prepare_controller(self.root, self.services))
        self.assertFalse(SubscriptionService(self.root).get_settings()["poll_enabled"])

    def test_old_task_never_runs_and_only_login_and_review_are_available(self):
        main = self.application()
        post = PostprocessService(self.root)
        task = post.create_task(av_id="T1", task_type="subscription", status="worker_done",
                                data={"worker_done": {"status": "worker_done"}})
        with (patch.object(main.lifecycle, "poll") as poll,
              patch.object(main.lifecycle, "network") as network,
              patch.object(main.lifecycle, "compute_config") as config,
              patch("app.controller.lifecycle.javdb") as catalog,
              patch("app.controller.lifecycle.start_transcode_storage") as storage,
              TestClient(main.app) as client):
            self.assertNotIn("upgrade_review", client.get("/api/auth/me").json())
            self.assertEqual(client.post("/api/auth/login", json={"username":"admin","password":"test-only"}).status_code, 200)
            review = client.get("/api/auth/me").json()["upgrade_review"]
            self.assertEqual(review["pending"], [{"id": task["id"], "status": "worker_done"}])
            for path in ("/api/subscriptions/tasks", "/api/compute/settings", "/api/v1/message",
                         "/api/postprocess/tasks/t/worker-done", "/move", "/scan/run"):
                self.assertEqual(client.post(path, json={}).status_code, 423)
            self.assertEqual(client.get("/api/subtitle/backend/status").status_code, 423)
            self.assertEqual(client.get("/health").status_code, 200)
            poll.assert_not_called()
            config.migrate_compute_config_ownership.assert_not_called()
            network.apply_system_proxy_settings.assert_not_called()
            catalog.start.assert_not_called()
            storage.assert_not_called()
            self.assertIsNone(main.postprocess_service)
        self.assertEqual(post.get_task(task["id"])["status"], "worker_done")

    def test_session_or_token_except_per_attempt_callbacks(self):
        main = self.application()
        post = main.get_postprocess_service()
        task = post.create_task(av_id="T", task_type="subscription", status="ignored",
                                data={"callback_token_hash": hashlib.sha256(b"attempt").hexdigest()})
        url = f"/api/postprocess/tasks/{task['id']}/worker-done"
        client = TestClient(main.app)
        self.addCleanup(client.close)
        for endpoint in ("/api/compute/settings", "/api/transcode/jobs", "/api/subtitle/jobs",
                         "/api/subtitle/upload", "/api/integrations/jellyfin/resolve", url):
            self.assertEqual(client.post(endpoint, json={}).status_code, 401, endpoint)
        self.assertEqual(client.get("/api/transcode/jobs", headers={"X-API-Key": "whatever"}).status_code, 401)
        for path in ("/subtitles/jobs/test/files/original_srt", "/api/subtitle/jobs/test/files/original_srt"):
            self.assertEqual(client.get(path).status_code, 401)
        with patch("app.shared.compute_api.transcode_inventory", return_value={"jobs": []}):
            with patch.dict(os.environ, SUBTITLE_API_TOKEN="sample"):
                self.assertEqual(client.get("/api/transcode/jobs", headers={"Authorization":"Bearer sample"}).status_code, 200)
                self.assertEqual(client.post(url, headers={"X-API-Key":"sample"}, json={}).status_code, 401)
            client.post("/api/auth/login", json={"username":"admin","password":"test-only"})
            with patch.object(main.subtitle_runtime, "get_subtitle_service") as service:
                service.return_value.file_for.side_effect = FileNotFoundError("missing")
                for path in ("/subtitles/jobs/test/files/original_srt", "/api/subtitle/jobs/test/files/original_srt"):
                    self.assertEqual(client.get(path).status_code, 404)
                self.assertEqual(service.return_value.file_for.call_count, 2)
            self.assertEqual(client.get("/api/transcode/jobs").status_code, 200)
            with patch.dict(os.environ, COMPUTE_NODE_ONLY="1"):
                self.assertEqual(client.get("/api/transcode/jobs").status_code, 401)
            self.assertEqual(client.post(url, json={}).status_code, 401)
            self.assertEqual(client.post(url, headers={"X-API-Key":"attempt"}, json={}).json()["status"], "ignored")

    def test_worker_registers_compute_routes_without_opening_controller_databases(self):
        main = self.application()
        with (patch.dict(os.environ, COMPUTE_NODE_ONLY="1", SUBTITLE_API_TOKEN="worker-test",
                         SUBTITLE_BACKEND_URL="http://controller.example.invalid"),
              patch.object(main, "get_postprocess_service") as post,
              patch.object(main, "get_system_settings_service") as system):
            client = TestClient(main.create_app())
            self.addCleanup(client.close)
            self.assertEqual(client.get("/health").json()["subtitle_mode"], "local")
            for path in ("/api/auth/me", "/api/task-center", "/api/subscriptions", "/api/system/settings"):
                self.assertEqual(client.get(path).status_code, 404, path)
            for path in ("/subtitles/jobs/test/files/original_srt", "/api/subtitle/jobs/test/files/original_srt"):
                self.assertEqual(client.get(path).status_code, 401, path)
            settings = {"target_codec": "h265", "target_encoder": "hevc_nvenc", "worker_auto_run": True}
            url = "/api/transcode/settings"
            self.assertEqual(client.post(url, json=settings).status_code, 401)
            reply = client.post(url, json=settings, headers={"X-API-Key": "worker-test"})
            self.assertEqual(reply.status_code, 200)
            self.assertIn("hevc_nvenc", reply.json()["ffmpeg_standard_command"])
            self.assertNotIn("worker_auto_run", reply.json()["settings"])
            main.handle_local_transcode_result("task", {"status": "worker_done"})
            system.assert_not_called()
            post.assert_not_called()
            self.assertFalse(self.path.exists())

    def test_initial_password_hint_not_in_logs_and_removed_after_change(self):
        stream = io.StringIO()
        with patch.dict(os.environ, MOVIEMUSE_ADMIN_PASSWORD=""), redirect_stdout(stream):
            service = SystemSettingsService(self.root)
        hint = service.initial_password_file
        password = hint.read_text().split("Password: ")[1].splitlines()[0]
        self.assertTrue(password)
        self.assertNotIn(password, stream.getvalue())
        self.assertNotIn(password, service.settings_file.read_text())
        if os.name == "posix":
            self.assertEqual(hint.stat().st_mode & 0o077, 0)
        service.update({"auth":{"password":"changed"}})
        self.assertFalse(hint.exists())


class ImageReleaseTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker-compose"), "Compose CLI required for offline config check")
    def test_beta_mounts_and_tag_are_independent_of_production(self):
        deploy = Path(__file__).resolve().parents[1] / "deploy" / "unraid-frontend"
        env = dict(os.environ, MOVIEMUSE_BETA_SHA="b" * 40, MOVIEMUSE_IMAGE_TAG="latest",
                   MOVIEMUSE_DATA_DIR="/production", MOVIEMUSE_SAFE_MODE="0",
                   DOCKER_HOST="tcp://127.0.0.1:1", DOCKER_CONTEXT="")
        for key in ("COMPOSE_PROJECT_NAME", "MOVIEMUSE_BETA_HTTP_PORT"):
            env.pop(key, None)
        command = ["docker-compose", "-f", "docker-compose.beta.yml", "config",
                   "--no-path-resolution", "--format", "json"]
        result = subprocess.run(command, cwd=deploy, env=env, capture_output=True, timeout=15, check=True)
        service = json.loads(result.stdout)["services"]["moviemuse-beta"]
        self.assertEqual(service["container_name"], "moviemuse-beta")
        self.assertTrue(service["image"].endswith(":sha-" + "b" * 40))
        self.assertEqual(str(service["ports"][0]["published"]), "18189")
        self.assertEqual(service["environment"]["MOVIEMUSE_SAFE_MODE"], "1")
        mounts = {v["target"]: v for v in service["volumes"]}
        self.assertEqual(set(mounts), {"/media", "/data", "/sandbox"})
        self.assertTrue(mounts["/media"]["read_only"])
        for target in ("/data", "/sandbox"):
            self.assertTrue(mounts[target]["source"].startswith("/mnt/user/appdata/moviemuse-beta/"))
        env["MOVIEMUSE_BETA_SHA"] = ""
        result = subprocess.run(command, cwd=deploy, env=env, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)

    def test_promotion_requires_stable_published_release(self):
        deploy = Path(__file__).resolve().parents[1] / "deploy" / "unraid-frontend"
        tags = runpy.run_path(str(deploy / "image_tags.py"))["image_tags"]
        sha = "a" * 40
        version = "refs/tags/v3.1.0"
        for event in ("push", "release", "workflow_dispatch"):
            for prerelease in (True, False):
                for ref in (version, version + "-beta.1", version + "-rc.1"):
                    result = tags(event, ref, sha, prerelease)
                    self.assertEqual("latest" in result, event == "release" and not prerelease and ref == version)
                    self.assertIn("sha-" + sha, result)
                    if event == "workflow_dispatch":
                        self.assertEqual(result, ["sha-" + sha])
                    elif ref != version:
                        self.assertIn("beta", result)
                        self.assertIn(ref.split("/")[-1], result)
        with self.assertRaises(ValueError):
            tags("release", version + "/latest", sha, False)
