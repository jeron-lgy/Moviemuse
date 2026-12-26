"""All paired development tests run offline and use disposable fixtures."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from devtools import unraid_link as link, unraid_pair as pair, unraid_sample as sample
from devtools.activity import jobs_busy
from devtools.pair_worker import allowed_request


class PairTests(unittest.TestCase):
    def test_reconnect_preserves_extra_settings_and_checks_pair(self):
        desired = link.compute_config("a"*43, False)
        saved = {**desired, "local_models": ["small"], "translation_backends": ["ollama"]}
        self.assertTrue(link.paired_settings_match(saved, desired))
        for key in ("subtitle_backend_token", "subtitle_backend_url", "subtitle_path_map"):
            self.assertFalse(link.paired_settings_match({**saved, key:"changed"}, desired))

    def test_legacy_ssh_poll_skips_resident_even_on_mixed_versions(self):
        from devtools import trial_transfer
        for info, count in (({"trial_enabled": True, "resident": True}, 0),
                            ({"trial_enabled": False}, 0), ({"trial_enabled": True}, 1)):
            stop, request = Mock(), Mock(return_value={"phase": "done"})
            stop.is_set.side_effect = [False, True]
            with self.subTest(info=info), patch.object(trial_transfer.httpx, "get") as get:
                get.return_value.raise_for_status.return_value.json.return_value = info
                trial_transfer.monitor(request, stop, Mock())
                self.assertEqual(request.call_count, count)
                if count:
                    request.assert_called_once_with("trial")

    def test_busy_resident_reconnect_does_not_wait_for_itself(self):
        with patch.object(pair.unraid.httpx, "Client") as client:
            request = client.return_value.__enter__.return_value.get
            request.return_value.raise_for_status.return_value.json.return_value = dict(
                version="running",pending=True,resident=True,busy=True)
            request.return_value.json.return_value = dict(status="ok")
            pair.unraid.verify("installed",reconnect=True)
            self.assertEqual(request.call_count,2)

    def test_config_uses_only_dev_endpoints_and_separate_credentials(self):
        token = "a" * 43
        controller = link.compute_config(token, False)
        worker = link.compute_config(token, True)
        self.assertEqual(worker["subtitle_api_token"], controller["subtitle_backend_token"])
        self.assertNotIn("subtitle_api_token", controller)
        self.assertNotIn("whisper_device", controller)
        self.assertEqual(controller["subtitle_backend_url"], f"http://{link.WORKER_HOST}:18198")
        self.assertEqual(worker["paired_controller_url"], f"http://{link.CONSOLE_HOST}:18197")
        self.assertEqual(worker["ollama_url"], "http://127.0.0.1:18199")
        self.assertEqual(worker["subtitle_path_map"], controller["subtitle_path_map"])
        self.assertEqual(worker["subtitle_path_map"], rf"/sandbox=\\{link.CONSOLE_HOST}\appdata\moviemuse-dev\test-media")
        with self.assertRaises(ValueError):
            link.compute_config("", True)

    def test_worker_management_remains_local(self):
        status = "/api/subtitle/node/status"
        self.assertTrue(allowed_request(link.CONSOLE_HOST, status, "good", "good"))
        self.assertTrue(allowed_request("127.0.0.1", "/api/worker/status", "", "good"))
        for host, path, key in [(link.CONSOLE_HOST, status, "wrong"), ("other.invalid", status, "good"),
                                (link.CONSOLE_HOST, "/api/worker/pair", "good"),
                                (link.CONSOLE_HOST, "/api/worker/models", "good")]:
            self.assertFalse(allowed_request(host, path, key, "good"))

    def test_egress_is_limited_to_the_matching_peer_port(self):
        for peer, other in [((link.WORKER_HOST, 18198), 18181), ((link.CONSOLE_HOST, 18197), 18188)]:
            check = link.connections(peer)
            check("socket.connect", (None, peer))
            check("socket.getaddrinfo", peer)
            check("socket.connect", (None, ("127.0.0.1", 18199)))
            with self.assertRaises(PermissionError):
                check("socket.connect", (None, (peer[0], other)))
            with self.assertRaises(PermissionError):
                check("socket.getaddrinfo", ("other.invalid", peer[1]))

    def test_worker_reload_selection(self):
        items = {"app/main.py": b"", "app/worker/api.py": b"", "app/shared/runtime.py": b"",
                 "app/controller/auth.py": b"", "frontend/src/main.js": b""}
        self.assertEqual(set(pair.worker_sources(items)), {"app/main.py", "app/worker/api.py", "app/shared/runtime.py"})

    def test_subscription_web_is_opt_in_and_excludes_the_old_controller_and_worker(self):
        peer = (link.WORKER_HOST, 18198)
        web = link.connections(peer, subscription_web=True)
        for target in [("example.org", 443), (link.HOSTS["proxy"], 7890), (link.CONSOLE_HOST, 8191)]:
            web("socket.getaddrinfo", target)
            web("socket.connect", (None, target))
            with self.assertRaises(PermissionError):
                link.connections(peer)("socket.connect", (None, target))
        for target in [(link.CONSOLE_HOST, 18188), (link.WORKER_HOST, 18181), ("other.invalid", 7890)]:
            with self.assertRaises(PermissionError):
                web("socket.connect", (None, target))

    def test_reload_waits_for_subtitle_and_controller(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for state, active in (("running", True), ("translating", True), ("completed", False)):
            (root / "subtitle_jobs.json").write_text(json.dumps([{"status": state}]))
            self.assertEqual(jobs_busy(None, root), active)
        with patch.object(pair, "WORKER_DATA", root), patch.object(pair.httpx, "get") as get:
            get.return_value.raise_for_status.return_value.json.return_value = {"busy": True}
            self.assertTrue(pair.busy())
            get.return_value.raise_for_status.return_value.json.return_value = {"busy": False}
            self.assertFalse(pair.busy())

    def test_sample_accepts_only_its_own_output_and_chinese_cues(self):
        number = "MMDEV-261223223121"
        valid = f"/sandbox/output/{number}/{number}.mp4"
        self.assertEqual(sample.resolve_output(valid, number), Path(link.MEDIA) / "output" / number / (number + ".mp4"))
        for bad in [valid.replace("/sandbox", "/media"), valid.replace("/output", "/output/../trash"),
                    valid.replace("/output", "/output/C:"), valid + ".bak"]:
            with self.assertRaises(ValueError):
                sample.resolve_output(bad, number)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "caption.srt"
        path.write_text("1\n00:00:00,400 --> 00:00:02,000\n早上好\n", encoding="utf-8")
        self.assertEqual(sample.subtitles(path, 4), [(.4, 2.)])
        with self.assertRaises(ValueError):
            sample.subtitles(path, 1)

    @unittest.skipUnless(os.name == "nt", "Windows CRT regression")
    def test_shutdown_pipe_does_not_block_numpy_import(self):
        script = """
import threading
from devtools.process_control import wait_for_parent
watch = threading.Thread(target=wait_for_parent)
watch.start()
import numpy
print('ok', flush=True)
watch.join()
"""
        import queue
        import threading
        with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            result = queue.Queue()
            threading.Thread(target=lambda: result.put(proc.stdout.readline()), daemon=True).start()
            try:
                self.assertEqual(result.get(timeout=15).strip(), b"ok")
            finally:
                proc.stdin.close()
                if proc.wait(timeout=10) != 0:
                    self.fail("shutdown pipe failed")
