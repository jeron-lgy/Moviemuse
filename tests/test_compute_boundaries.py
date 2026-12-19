"""Exercise both sides of the compute boundary without a live NAS or GPU."""

import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi import FastAPI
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

    def test_pairing_and_compute_access_without_loading_whisper(self):
        service = Mock()
        worker = FastAPI()
        register_worker_routes(worker, service)
        register_compute_routes(
            worker, get_subtitle_service=service, save_local_compute_settings=Mock(),
            update_transcode_settings=Mock(), create_transcode_job=Mock(),
            require_worker_compute_enabled=Mock(),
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
        self.assertEqual(response.json(), {"jobs": [], "total": 0, "active": 0})
        service.assert_not_called()

    def run_job(self, callback_url="", returncode=0):
        job = {
            "id": "j1", "task_id": "t1", "input_path": str(self.root / "in.mp4"),
            "output_path": str(self.root / "out.mp4"), "callback_url": callback_url,
            "callback_token": "test-only",
        }
        transcode.transcode_jobs["j1"] = job
        local = Mock()
        process = Mock(stderr=io.BytesIO(b""))
        process.wait.return_value = returncode
        process.poll.return_value = returncode
        with (
            patch.object(transcode, "probe_video_duration", return_value=10),
            patch.object(transcode, "transcode_ffmpeg_command", return_value=["ffmpeg"]),
            patch.object(transcode, "copy_transcode_output_timestamps", return_value={}),
            patch.object(transcode.subprocess, "Popen", return_value=process),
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
        store.get_task.return_value = {"status": "transcoding"}
        worker_results.apply_local_result(store, task_id, payload, validate)
        validate.assert_called_once_with(task_id, output_path=str(self.root / "out.mp4"), worker_result=payload)

    def test_failed_local_transcode_does_not_activate_media(self):
        local, post = self.run_job(returncode=1)
        post.assert_not_called()
        store, validate = Mock(), Mock()
        store.get_task.return_value = {"status": "transcoding"}
        worker_results.apply_local_result(store, *local.call_args.args, validate)
        validate.assert_not_called()
        self.assertEqual(store.update_task.call_args.kwargs["error_code"], "worker_failed")
