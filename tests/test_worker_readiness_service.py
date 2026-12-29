from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.worker.worker_readiness_service import WorkerReadinessService


class WorkerReadinessServiceTest(unittest.TestCase):
    def test_paused_media_check_never_creates_a_probe_even_if_paused_during_scan(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as root, patch.object(Path, "open", side_effect=AssertionError):
            for enabled in (False, True):
                read, write = WorkerReadinessService._media_access_check(
                    [Path(root)], compute_enabled=enabled, enabled_section=lambda: nullcontext(False)
                )
                self.assertEqual((read["status"], write["status"]), ("pass", "warning"))
                self.assertIn("跳过", write["summary"])

    def test_probe_never_writes_outside_the_configured_worker_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = self.ready_inputs(root)
            payload["settings"].allowed_media_dirs = [root / "locked"]
            service = WorkerReadinessService()
            with (patch.object(service, "_ffmpeg_check", return_value={"id": "ffmpeg", "status": "pass"}),
                  patch.object(Path, "open") as opened, patch.object(Path, "unlink") as removed):
                result = service.scan(**payload)
            self.assertFalse(result["ready"])
            opened.assert_not_called()
            removed.assert_not_called()
            read = next(c for c in result["checks"] if c["id"] == "media_read")
            self.assertIn("允许", read["detail"])

    def test_probe_collision_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (patch("app.worker.worker_readiness_service.os.getpid", return_value=12),
                  patch("app.worker.worker_readiness_service.uuid.uuid4", return_value=SimpleNamespace(hex="abcd"))):
                collision = root / ".moviemuse-worker-write-test-12-abcd.tmp"
                collision.write_bytes(b"existing")
                read, write = WorkerReadinessService._media_access_check([root], [root])
                self.assertEqual((read["status"], write["status"]), ("pass", "fail"))
                self.assertEqual(collision.read_bytes(), b"existing")

    def test_missing_ffmpeg_explains_the_external_dependency(self):
        with patch("app.worker.worker_readiness_service.shutil.which", return_value=None):
            check = WorkerReadinessService._ffmpeg_check("missing-ffmpeg")
        self.assertIn("PATH", check["detail"])
        self.assertEqual(WorkerReadinessService._next_action([check])["id"], "ffmpeg")

    def ready_inputs(self, root: Path) -> dict[str, object]:
        return {
            "settings": SimpleNamespace(path_map=[("/media", str(root))]),
            "compute_enabled": True,
            "controller_synced_at": 123.0,
            "gpus": [{"name": "NVIDIA GeForce RTX 5090", "memory_total_mb": 32768}],
            "gpu_runtime": {"status": "ready"},
            "models": [{"id": "large-v3-turbo", "label": "large-v3-turbo", "active": True, "installed": True, "verified": True}],
            "recommended_model": "large-v3-turbo",
            "ffmpeg_bin": "ffmpeg",
        }

    def test_missing_ffprobe_blocks_transcode_readiness(self) -> None:
        with (patch("app.worker.worker_readiness_service.shutil.which", return_value="ffmpeg"),
              patch("app.worker.worker_readiness_service.find_ffprobe", return_value=None)):
            result = WorkerReadinessService._ffmpeg_check("ffmpeg")
        self.assertEqual(result["status"], "fail")
        self.assertIn("ffprobe", str(result))

    def test_ready_scan_verifies_read_write_and_removes_probe(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "media.mkv").write_bytes(b"video")
            service = WorkerReadinessService()
            encoder_output = " V..... av1_nvenc NVIDIA NVENC av1 encoder\n V..... hevc_nvenc NVIDIA NVENC hevc encoder"
            with patch("app.worker.worker_readiness_service.shutil.which", return_value="ffmpeg"), patch(
                "app.worker.worker_readiness_service.subprocess.run",
                return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout=encoder_output, stderr=""),
            ):
                result = service.scan(**self.ready_inputs(root))

            self.assertTrue(result["ready"])
            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["next_action"]["id"], "none")
            self.assertFalse(list(root.glob(".moviemuse-worker-write-test-*.tmp")))
            checks = {item["id"]: item for item in result["checks"]}
            self.assertEqual(checks["media_read"]["status"], "pass")
            self.assertEqual(checks["media_write"]["status"], "pass")
            self.assertEqual(checks["ffmpeg"]["status"], "pass")

    def test_missing_path_map_is_blocking_and_points_to_controller(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorkerReadinessService()
            payload = self.ready_inputs(Path(temp_dir))
            payload["settings"] = SimpleNamespace(path_map=[])
            with patch("app.worker.worker_readiness_service.shutil.which", return_value="ffmpeg"), patch(
                "app.worker.worker_readiness_service.subprocess.run",
                return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="av1_nvenc", stderr=""),
            ):
                result = service.scan(**payload)

            self.assertFalse(result["ready"])
            self.assertGreaterEqual(result["blocking_count"], 3)
            self.assertEqual(result["next_action"]["id"], "controller")
            self.assertEqual(result["next_action"]["check_id"], "path_map")

    def test_disabled_compute_is_first_action_when_environment_is_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorkerReadinessService()
            payload = self.ready_inputs(Path(temp_dir))
            payload["compute_enabled"] = False
            with patch("app.worker.worker_readiness_service.shutil.which", return_value="ffmpeg"), patch(
                "app.worker.worker_readiness_service.subprocess.run",
                return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="av1_nvenc", stderr=""),
            ):
                result = service.scan(**payload)

            self.assertFalse(result["ready"])
            self.assertEqual(result["blocking_count"], 0)
            self.assertEqual(result["next_action"]["id"], "start")

    def test_blocking_runtime_is_repaired_before_starting_compute(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorkerReadinessService()
            payload = self.ready_inputs(Path(temp_dir))
            payload["compute_enabled"] = False
            payload["gpu_runtime"] = {"status": "installing", "job": {"message": "正在安装 GPU 运行环境"}}
            with patch("app.worker.worker_readiness_service.shutil.which", return_value="ffmpeg"), patch(
                "app.worker.worker_readiness_service.subprocess.run",
                return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="av1_nvenc", stderr=""),
            ):
                result = service.scan(**payload)

            checks = {item["id"]: item for item in result["checks"]}
            self.assertEqual(checks["gpu_runtime"]["status"], "fail")
            self.assertEqual(result["next_action"]["id"], "gpu_runtime")


if __name__ == "__main__":
    unittest.main()
