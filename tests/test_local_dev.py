"""Development launcher tests must never use a developer's active sandbox."""
import json
import os
import socket
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from devtools import launcher, scenarios, server


def clip(path, frequency):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(str(frequency), encoding="ascii")


class LocalDevTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(launcher, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, launcher.clean_environment(), clear=True))
        self.enterContext(patch.object(scenarios, "make_clip", clip))

    def test_reset_preserves_previous_changes_and_failed_reset_does_not_switch(self):
        old = launcher.select(self.root, "demo")
        sample = old / "media/input/DEMO-101.mp4"
        sample.write_bytes(b"changed")
        new = launcher.select(self.root, "demo")
        self.assertNotEqual(old, new)
        self.assertNotEqual((new / "media/input/DEMO-101.mp4").read_bytes(), b"changed")
        self.assertEqual(launcher.select(self.root, use=old.name), old)
        self.assertEqual(sample.read_bytes(), b"changed")
        with patch.object(scenarios, "make_clip", side_effect=RuntimeError("fail")):
            with self.assertRaises(RuntimeError):
                launcher.select(self.root, "demo")
        self.assertEqual(launcher.select(self.root), old)
        for name in ("../docker-test", str(new), "local-console", ""):
            with self.assertRaises(ValueError):
                launcher.select(self.root, use=name)

    def test_scenarios_are_isolated_and_have_deterministic_states(self):
        from app.controller.postprocess_service import PostprocessService
        from app.controller.subscription_service import SubscriptionService

        for scene, counts in {"demo": (5, 2, 1), "empty": (0, 0, 0), "conflict": (2, 1, 0),
                              "retry": (1, 0, 0), "library": (1, 1, 1), "upgrade": (3, 1, 0)}.items():
            with self.subTest(scene=scene):
                run = launcher.select(self.root, scene)
                post = PostprocessService(run / "console")
                subs = SubscriptionService(run / "console")
                tasks = post.list_tasks()
                self.assertEqual((len(tasks), len(subs.get_subscribed_av()), len(post.list_versions())), counts)
                self.assertFalse(subs.get_settings()["poll_enabled"])
                for key in ("worker_auto_run", "external_qb_adopt_enabled", "external_qb_trash_source_enabled"):
                    self.assertFalse(post.get_settings()[key])
                for task in tasks:
                    path = Path(task["input_path"] or task["output_path"])
                    self.assertTrue(path.is_file() and path.is_relative_to(run / "media"))
                peers = {t["id"] for t in tasks if t["av_id"] == "DEMO-102"}
                self.assertEqual(post.dispatch_conflicts(), peers)
                if peers:
                    record = next(r for r in subs.get_subscribed_av() if r["id"] == "DEMO-102")
                    self.assertEqual(record["qb_hash"], "a" * 40)
                with closing(sqlite3.connect(post.db_file)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    marked = db.execute("SELECT 1 FROM sqlite_master WHERE name='moviemuse_upgrades'").fetchone()
                    self.assertEqual(bool(marked), scene != "upgrade")

    def test_pair_and_environment_ignore_production_configuration(self):
        run = launcher.select(self.root, "empty")
        console, worker = "http://127.0.0.1:18210", "http://127.0.0.1:18211"
        scenarios.configure_pair(run, console, worker)
        def config(role):
            return json.loads((run / role / "compute_settings.json").read_text(encoding="utf-8"))
        token = config("worker")["subtitle_api_token"]
        self.assertEqual(token, config("console")["subtitle_backend_token"])
        self.assertEqual(config("console")["subtitle_backend_url"], worker)
        scenarios.configure_pair(run, console, worker)
        self.assertNotEqual(token, config("worker")["subtitle_api_token"])
        with patch.dict(os.environ, {"APP_DATA_DIR": "bad", "MEDIA_DIRS": "bad", "SUBTITLE_BACKEND_URL": "bad",
                                     "SUBTITLE_PATH_MAP": "bad", "MOVIEMUSE_UPGRADE_APPROVAL": "bad"}):
            for name in launcher.DEFAULTS:
                _, _, env = launcher.command(name, run, launcher.DEFAULTS)
                self.assertNotIn("bad", env.values())
                if name in launcher.ROLES:
                    self.assertEqual(Path(env["APP_DATA_DIR"]), run / name)
                    self.assertEqual(Path(env["MEDIA_DIRS"]), run / "media")
        with self.assertRaises(PermissionError):
            server.local_connections("socket.connect", (None, ("192.0.2.1", 18181)))
        server.local_connections("socket.connect", (None, ("127.0.0.1", 18181)))

    def test_loopback_callback_requires_exact_opt_in_pair(self):
        from app.controller.subtitles.remote import require_remote_callback_url
        local = "http://127.0.0.1:18180"
        worker = "http://127.0.0.1:18181"
        with patch.dict(os.environ, CONSOLE_PUBLIC_URL=local, SUBTITLE_BACKEND_URL=worker):
            with self.assertRaises(RuntimeError):
                require_remote_callback_url("test")
            os.environ["MOVIEMUSE_DEV_LOOPBACK_PAIR"] = f"{local},{worker}"
            self.assertEqual(require_remote_callback_url("test"), local + "/api/postprocess/tasks/test/worker-done")
            os.environ["SUBTITLE_BACKEND_URL"] = "http://192.0.2.1:18181"
            with self.assertRaises(RuntimeError):
                require_remote_callback_url("test")

    def test_reload_routing_and_busy_guard(self):
        self.assertEqual(launcher.affected([Path("controller/scan.py")]), {"console"})
        self.assertEqual(launcher.affected([Path("worker/status.py")]), {"worker"})
        for path in ("shared/transcode.py", "main.py"):
            self.assertEqual(launcher.affected([Path(path)]), set(launcher.ROLES))
        run = launcher.select(self.root, "demo")
        self.assertFalse(launcher.busy(run))
        jobs = run / "worker/subtitle_jobs.json"
        jobs.write_text('[{"status":"translating"}]')
        self.assertTrue(launcher.busy(run))
        jobs.write_text("[]")
        with closing(sqlite3.connect(run / "worker/transcode_jobs.sqlite3")) as db:
            db.execute("CREATE TABLE jobs (receipt TEXT)")
            db.execute("INSERT INTO jobs VALUES (?)", ('{"status":"transcoding"}',))
            db.commit()
            self.assertTrue(launcher.busy(run))
            db.execute("UPDATE jobs SET receipt=?", ('{"status":"worker_done"}',))
            db.commit()
        self.assertFalse(launcher.busy(run))
        with closing(sqlite3.connect(run / "console/subscriptions.sqlite3")) as db:
            db.execute("UPDATE postprocess_tasks SET status='sent_to_worker' WHERE av_id='DEMO-101'")
            db.commit()
        self.assertTrue(launcher.busy(run))

    def test_port_collision_does_not_start_a_second_instance(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            with self.assertRaises(RuntimeError):
                launcher.check_ports({"console": sock.getsockname()[1]})
        with self.assertRaises(ValueError):
            launcher.check_ports({"console": 18180, "worker": 18180})
