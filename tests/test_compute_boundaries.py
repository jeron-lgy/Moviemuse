"""Exercise both sides of the compute boundary without a live NAS or GPU."""

import io
import os
import shutil
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.controller import worker_connection, worker_results
from app.shared import transcode
from app.shared.compute_api import register_compute_routes
from app.shared.compute_settings import SECRET_PLACEHOLDER
from app.shared.subtitle_service import load_compute_config
from app.worker import pairing
from app.worker.api import register_worker_routes


class ComputeBoundaryTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.root),
                                     COMPUTE_NODE_ONLY="1", SUBTITLE_API_TOKEN=""))
        self.enterContext(patch.object(pairing, "worker_pairing_state", {}))
        self.enterContext(patch.object(transcode, "transcode_jobs", {}))
        (self.root / "in.mp4").write_bytes(b"source")

    def test_non_ascii_digits_are_rejected_without_consuming_pairing_code(self):
        with patch.object(pairing.secrets, "randbelow", return_value=123456):
            self.assertFalse(pairing.consume_worker_pairing_code("１２３４５６"))
            self.assertTrue(pairing.consume_worker_pairing_code("123456"))

    def test_paused_advertisement_keeps_review_but_hides_handoff_until_resume(self):
        from app.worker import status
        from app.worker.worker_service import WorkerRuntimeControl

        runtime = WorkerRuntimeControl(self.root)
        with patch.object(status, "worker_runtime_control", runtime):
            runtime.set_enabled(False)
            paused = status._runtime_advertisement()
            self.assertFalse(paused["compute_enabled"])
            self.assertIn("history_review", paused["capabilities"])
            self.assertNotIn("library_handoff", paused["capabilities"])
            runtime.set_enabled(True)
            resumed = status._runtime_advertisement()
            self.assertTrue(resumed["compute_enabled"])
            self.assertIn("library_handoff", resumed["capabilities"])
            self.assertNotIn("library_handoff", paused["capabilities"])
            self.assertGreater(resumed["maintenance_resumed_at"], 0)

    def test_paused_worker_rejects_all_handoff_phases(self):
        worker = FastAPI()
        enabled = Mock(side_effect=HTTPException(503, "paused"))
        register_compute_routes(worker, get_subtitle_service=Mock(), save_local_compute_settings=Mock(),
                                update_transcode_settings=Mock(), create_transcode_job=Mock(),
                                require_worker_compute_enabled=enabled)
        with (TestClient(worker) as client, patch.dict(os.environ, SUBTITLE_API_TOKEN="test-only"),
              patch("app.shared.compute_api.worker_id", return_value="original"),
              patch.object(transcode, "accept_library_receipt") as accept):
            for phase in ("archived", "releasing", "released"):
                response = client.post("/api/transcode/jobs/old/library-handoff", headers={"X-API-Key":"test-only"},
                                       json={"worker_id":"original", "protocol_version":1, "phase":phase})
                self.assertEqual(response.status_code, 503)
            accept.assert_not_called()

    def test_pairing_and_compute_access_without_loading_whisper(self):
        service = Mock()
        worker = FastAPI()
        register_worker_routes(worker, service)
        register_compute_routes(
            worker, get_subtitle_service=service, save_local_compute_settings=Mock(),
            update_transcode_settings=Mock(), create_transcode_job=Mock(),
            require_worker_compute_enabled=lambda: None,
        )
        client = self.enterContext(TestClient(worker, client=("127.0.0.1", 50000)))
        with patch.dict(os.environ, COMPUTE_NODE_ONLY="0"):
            self.assertEqual(client.get("/api/worker/discovery").status_code, 404)
        self.assertEqual(client.get("/api/transcode/jobs").status_code, 401)

        controller = FastAPI()
        save = Mock()
        worker_connection.register_connection_routes(
            controller, save_console_compute_config=save,
            subtitle_backend_status=lambda: {"online": True},
            sync_remote_compute_settings=lambda: {},
        )
        console = self.enterContext(TestClient(controller))
        url = "http://127.0.0.1:18181"
        callback = "http://192.168.1.10:18188"
        self.enterContext(patch.object(pairing.secrets, "randbelow", side_effect=[123456, 654321]))
        code = pairing.worker_pairing_payload(include_code=True)["code"]
        # Forward the actual pairing request through ASGI instead of the network.
        with patch.object(worker_connection, "httpx") as transport, patch("app.worker.status.gpu_summary", return_value=[]):
            transport.Client.return_value.__enter__.return_value = client
            result = console.post("/api/subtitle/pair", json={
                "worker_url": url, "controller_url": callback, "pairing_code": code,
            })
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["connection"]["subtitle_backend_token"], SECRET_PLACEHOLDER)
        config = load_compute_config(self.root)
        self.assertEqual(config["paired_controller_url"], callback)
        token = config["subtitle_api_token"]
        save.assert_called_once_with({
            "subtitle_backend_url": url, "subtitle_backend_token": token, "console_public_url": callback,
        })
        # Discovery refreshes the code after successful pairing. The old code must no longer work.
        self.assertFalse(pairing.consume_worker_pairing_code(code))
        self.assertFalse(result.json()["worker"]["pairing_required"])
        self.assertEqual(client.get("/api/transcode/jobs").status_code, 401)
        response = client.get("/api/transcode/jobs", headers={"X-API-Key": token})
        inventory = response.json()
        self.assertEqual(inventory.pop("protocol_version"), 1)
        self.assertEqual(inventory.pop("worker_id"), (self.root / "worker-id").read_text())
        self.assertEqual(inventory, {"jobs": [], "total": 0, "active": 0})
        for path in ("/api/transcode/jobs", "/api/transcode/jobs/j/cancel", "/api/transcode/storage"):
            for payload in ({"worker_id": "not-this-device"}, {"protocol_version": 2}, {"protocol_version": True}):
                rejected = client.post(path, json=payload, headers={"X-API-Key": token})
                self.assertEqual(rejected.status_code, 409, path)
        for header in ({"X-MovieMuse-Protocol": "99"}, {"X-MovieMuse-Worker": "wrong"}):
            rejected = client.get("/api/transcode/jobs", headers={"X-API-Key": token, **header})
            self.assertEqual(rejected.status_code, 409)
        service.assert_not_called()

    def run_job(self, callback_url="", returncode=0):
        job = {
            "id": "j1", "task_id": "t1", "input_path": str(self.root / "in.mp4"),
            "output_path": str(self.root / "out.mp4"), "callback_url": callback_url,
            "callback_token": "test-only",
        }
        transcode.transcode_jobs["j1"] = job
        local = Mock()

        def command(staged):
            return ["ffmpeg", staged["output_path"]]

        def launch(args):
            # An encoder creates the file only after the pre-launch collision check.
            with Path(args[-1]).open("xb") as stream:
                stream.write(b"x" * 4096)
            return process

        probe = {"format": {"duration": "10"}, "streams": [{"codec_type": "video", "width": 128, "height": 96}]}
        process = Mock(stderr=io.BytesIO(b""))
        process.wait.return_value = returncode
        process.poll.return_value = returncode
        with (
            patch.object(transcode, "probe_video_duration", return_value=10),
            patch.object(transcode, "transcode_ffmpeg_command", side_effect=command),
            patch.object(transcode, "run_ffprobe", return_value=probe),
            patch.object(transcode, "copy_transcode_output_timestamps", return_value={}),
            patch.object(transcode, "_launch_ffmpeg", side_effect=launch),
            patch.object(transcode.httpx, "Client") as transport,
        ):
            transcode.run_transcode_job_background("j1", local)
        return local, transport.return_value.__enter__.return_value.post

    def test_remote_result_only_goes_to_controller(self):
        url = "http://controller.test/done"
        local, post = self.run_job(url)
        local.assert_not_called()
        post.assert_called_once()
        self.assertEqual(post.call_args.args, (url,))
        self.assertEqual(post.call_args.kwargs["headers"], {"X-API-Key": "test-only"})
        self.assertEqual(post.call_args.kwargs["json"]["status"], "worker_done")

    def test_cancel_before_launch_prevents_process_creation(self):
        transcode.transcode_jobs["j"] = {"id": "j", "task_id": "t", "status": "queued"}
        result = transcode.cancel_transcode_job("j", "t")
        self.assertEqual(result["status"], "cancelled")
        with patch.object(transcode, "_launch_ffmpeg") as spawn:
            transcode.run_transcode_job_background("j", Mock())
            spawn.assert_not_called()

    @skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_authenticated_cancel_waits_for_real_ffmpeg_exit_without_removing_output(self):
        worker = FastAPI()
        enabled = Mock(side_effect=AssertionError("cancellation must work while paused"))
        register_compute_routes(worker, get_subtitle_service=Mock(), save_local_compute_settings=Mock(),
                                update_transcode_settings=Mock(), create_transcode_job=Mock(),
                                require_worker_compute_enabled=enabled)
        client = self.enterContext(TestClient(worker))
        self.enterContext(patch.dict(os.environ, SUBTITLE_API_TOKEN="test-only"))
        output = self.root / "existing.mkv"
        transcode.transcode_jobs["j"] = {"id": "j", "task_id": "t", "status": "queued", "output_path": str(output),
                                         "input_path": str(self.root / "in.mp4")}
        command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi",
                   "-i", "color=size=32x32:rate=5", "-t", "30", "-c:v", "mpeg4"]
        self.enterContext(patch.object(transcode, "probe_video_duration", return_value=30))
        self.enterContext(patch.object(transcode, "transcode_ffmpeg_command",
                                       side_effect=lambda job: [*command, job["output_path"]]))
        callback = Mock()
        thread = threading.Thread(target=transcode.run_transcode_job_background, args=("j", callback), daemon=True)
        thread.start()
        process = None
        try:
            deadline = time.monotonic() + 5
            while not process and time.monotonic() < deadline:
                with transcode.transcode_jobs_lock:
                    process = transcode._transcode_processes.get("j")
                time.sleep(0.01)
            self.assertIsNotNone(process)
            output.write_bytes(b"keep")
            url = "/api/transcode/jobs/j/cancel"
            self.assertEqual(client.post(url, json={"task_id": "t"}).status_code, 401)
            headers = {"X-API-Key": "test-only"}
            self.assertEqual(client.post(url, json={"task_id": "other"}, headers=headers).status_code, 409)
            self.assertIsNone(process.poll())
            for _ in range(2):
                response = client.post(url, json={"task_id": "t"}, headers=headers)
                self.assertEqual(response.json(), {"status": "cancelled", "job_id": "j", "task_id": "t", "protocol_version": 1,
                                               "worker_id": (self.root / "worker-id").read_text()})
                self.assertIsNotNone(process.poll())
        finally:
            if process and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(output.read_bytes(), b"keep")
        self.assertEqual(transcode.transcode_job_snapshot("j")["status"], "cancelled")
        callback.assert_not_called()
        enabled.assert_not_called()

    def test_local_completion_does_not_reactivate_terminal_task(self):
        local, post = self.run_job()
        post.assert_not_called()
        local.assert_called_once()
        task_id, payload = local.call_args.args
        self.assertEqual(task_id, "t1")
        store, validate = Mock(), Mock()
        store.get_task.return_value = {"status": "completed"}
        worker_results.apply_local_result(store, task_id, payload, validate)
        validate.assert_not_called()
        store.update_task.assert_not_called()
        store.get_task.return_value = {"id": "t1", "status": "transcoding", "data": {}}
        worker_results.apply_local_result(store, task_id, payload, validate)
        validate.assert_called_once_with(task_id, output_path=str(self.root / "out.mp4"), worker_result=payload)

    def test_failed_local_transcode_does_not_activate_media(self):
        local, post = self.run_job(returncode=1)
        post.assert_not_called()
        store, validate = Mock(), Mock()
        store.get_task.return_value = {"id": "t1", "status": "transcoding", "data": {}}
        worker_results.apply_local_result(store, *local.call_args.args, validate)
        validate.assert_not_called()
        self.assertEqual(store.update_task.call_args.kwargs["error_code"], "worker_failed")
