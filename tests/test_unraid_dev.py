"""Exercise the dev deployment locally. No network, Docker or live project data."""
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtools import unraid, unraid_hosts, unraid_install as installer, unraid_server


class UnraidDevTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(unraid_server, "ROOT", self.root))
        self.preflight = self.enterContext(patch.object(installer, "preflight"))
        self.files = {"app/main.py": b"x=1", "frontend/dist/index.html": b"hello",
                      "devtools/unraid_server.py": b"pass", "app/controller/demo.py": b"pass"}

    def publish(self, files, previous="", substitute=None):
        old = json.loads((self.root / "versions" / previous / "manifest.json").read_bytes()) if previous else {}
        target = installer.digest(installer.encode(unraid.hashes(files)))
        payload = unraid.delta(substitute or files, old)
        installer.install(self.root, io.BytesIO(payload), previous, target)
        return target

    def test_delta_reuses_unchanged_files_and_omits_deleted_paths(self):
        first = self.publish(self.files)
        self.assertEqual(unraid.delta(self.files, unraid.hashes(self.files)), b"")
        updated = self.files | {"frontend/dist/index.html": b"world"}
        with tarfile.open(fileobj=io.BytesIO(unraid.delta(updated, unraid.hashes(self.files)))) as tar:
            self.assertEqual(tar.getnames(), ["frontend/dist/index.html", "manifest.json"])
        second = self.publish(updated, first)
        self.assertEqual(unraid_server.backend(first), unraid_server.backend(second))
        del updated["app/controller/demo.py"]
        third = self.publish(updated, second)
        self.assertNotEqual(unraid_server.backend(second), unraid_server.backend(third))
        versions = self.root / "versions"
        self.assertTrue((versions / first / "app/controller/demo.py").exists())
        self.assertFalse((versions / third / "app/controller/demo.py").exists())
        self.assertEqual((versions / third / "app/main.py").read_bytes(), b"x=1")
        self.assertEqual(self.publish(self.files, third), first)

    def test_failed_preflight_hash_mismatch_or_stale_sender_never_switches_active(self):
        first = self.publish(self.files)
        bad = self.files | {"app/main.py": b"broken("}
        with self.assertRaises(ValueError):
            self.publish(self.files, substitute=bad)
        with self.assertRaises(ValueError):
            self.publish(bad, first, substitute=bad | {"app/main.py": b"wrong"})
        self.preflight.side_effect = SyntaxError("broken")
        with self.assertRaises(SyntaxError):
            self.publish(bad, first)
        self.assertEqual((self.root / "active").read_text(), first)
        self.assertEqual([p.name for p in (self.root / "versions").iterdir()], [first])

    def test_refuse_paths_outside_controller_bundle(self):
        for name in ["app/../oops.py", "/app/main.py", "app/.local/secret.py", "app/secrets.py",
                     "data/subscriptions.sqlite3", "devtools/launcher.py", "app/config.json",
                     "frontend/dist/assets/.env", "frontend/dist/assets/main.js.map",
                     "frontend/worker/src/index.js", "app/static/movie.mp4", "app\\..\\oops.py"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.publish(self.files | {name: b"oops"})
        self.assertFalse((self.root / "active").exists())

    def test_rechecks_inherited_files(self):
        first = self.publish(self.files)
        (self.root / "versions" / first / "app/main.py").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.publish(self.files | {"frontend/dist/index.html": b"world"}, first)
        self.assertEqual((self.root / "active").read_text(), first)

    def test_dry_run_never_contacts_host(self):
        with patch.object(unraid, "bundle", return_value=self.files), patch.object(unraid, "remote") as remote:
            unraid.sync({}, dry_run=True)
        remote.assert_not_called()

    def test_development_profile_contains_only_validated_peer_addresses(self):
        path = self.root / "local.unraid.json"
        default = unraid_hosts.read_hosts(path)
        self.assertEqual(set(default), {"console", "worker", "qb", "proxy"})
        profile = default | {"console": "10.0.0.8", "worker": "10.0.0.9"}
        path.write_text(json.dumps(profile), encoding="utf-8-sig")
        self.assertEqual(unraid_hosts.read_hosts(path), profile)
        for invalid in [profile | {"token": "extra"}, profile | {"qb": "example.org"},
                        profile | {"worker": "127.0.0.1"}, profile | {"proxy": "8.8.8.8"}, {}]:
            path.write_text(json.dumps(invalid), encoding="utf-8")
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                unraid_hosts.read_hosts(path)
        with patch.object(unraid, "LOCAL", self.root / "missing"), patch.object(unraid.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                unraid.remote("read")
            run.assert_not_called()

    def test_pinned_dependencies_do_not_require_development_git_history(self):
        path = self.root / "Dockerfile"
        path.write_bytes(b"FROM initial\r\n")
        with (patch.object(unraid, "ROOT", self.root),
              patch.object(unraid, "DEPS", {"Dockerfile": unraid.digest(b"FROM initial\n")}),
              patch.object(unraid, "sources", return_value=self.files),
              patch.object(unraid, "build_ui", return_value={})):
            unraid.bundle(self.files)
            path.write_bytes(b"FROM changed\n")
            with self.assertRaises(ValueError):
                unraid.bundle(self.files)

    def test_cache_key_only_depends_on_ui_inputs(self):
        inputs = self.files | {"frontend/src/main.js": b"x=1"}
        with patch.object(unraid.subprocess, "run") as run, patch.object(unraid, "sources") as sources, \
                patch.object(unraid, "build_ui", return_value={}) as build:
            run.return_value.returncode = 0
            for changes in ({}, {"app/main.py": b"x=2"}, {"frontend/src/main.js": b"x=2"}):
                sources.return_value = inputs | changes
                unraid.bundle(sources.return_value)
            first, second, third = build.call_args_list
            self.assertEqual(first, second)
            self.assertNotEqual(second, third)
