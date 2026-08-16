from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase, mock


class WorkerSystemMetricsTests(TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="moviemuse-worker-metrics-")
        os.environ["APP_DATA_DIR"] = self.temporary.name
        import app.main as main

        self.main = main

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_cpu_usage_uses_system_time_deltas(self) -> None:
        usage = self.main.cpu_usage_from_system_times(
            (100, 1_000, 1_000),
            (150, 1_100, 1_100),
        )
        self.assertEqual(usage, 75)

    def test_gpu_probe_never_creates_a_windows_console(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["nvidia-smi"],
            returncode=0,
            stdout="NVIDIA GeForce RTX 5090, 32768, 1024, 12, 45, 610.88\n",
        )
        with (
            mock.patch.object(self.main.shutil, "which", return_value="C:/Windows/nvidia-smi.exe"),
            mock.patch.object(self.main.subprocess, "run", return_value=completed) as run,
        ):
            result = self.main.gpu_summary()

        self.assertEqual(result[0]["name"], "NVIDIA GeForce RTX 5090")
        self.assertEqual(run.call_args.kwargs["creationflags"], self.main.WINDOWS_CREATE_NO_WINDOW)

    def test_ffprobe_never_creates_a_windows_console(self) -> None:
        completed = subprocess.CompletedProcess(args=["ffprobe"], returncode=0, stdout='{"streams":[]}')
        with (
            mock.patch.object(self.main.shutil, "which", return_value="C:/ffmpeg/ffprobe.exe"),
            mock.patch.object(self.main.subprocess, "run", return_value=completed) as run,
        ):
            result = self.main.run_ffprobe(Path("C:/Media/movie.mkv"))

        self.assertEqual(result, {"streams": []})
        self.assertEqual(run.call_args.kwargs["creationflags"], self.main.WINDOWS_CREATE_NO_WINDOW)

    def test_running_transcode_progress_is_not_reported_as_an_error(self) -> None:
        progress_line = "frame=87974 fps=260 time=00:46:35.02 speed=8.66x"
        with (
            mock.patch.object(self.main, "transcode_jobs_payload", return_value=[{
                "id": "transcode-1",
                "input_path": "C:/Media/movie.mkv",
                "status": "running",
                "progress_percent": 33,
                "message": progress_line,
                "stderr_tail": progress_line,
                "updated_at": 2,
            }]),
            mock.patch.object(self.main, "get_subtitle_service") as subtitle_service,
        ):
            subtitle_service.return_value.list_jobs.return_value = []
            items = self.main.worker_activity_items()

        self.assertEqual(items[0]["status"], "running")
        self.assertEqual(items[0]["error"], "")
        self.assertEqual(items[0]["message"], progress_line)

    def test_failed_transcode_uses_stderr_as_error_fallback(self) -> None:
        failure_line = "Error while opening encoder"
        with (
            mock.patch.object(self.main, "transcode_jobs_payload", return_value=[{
                "id": "transcode-2",
                "input_path": "C:/Media/movie.mkv",
                "status": "failed",
                "stderr_tail": failure_line,
                "updated_at": 2,
            }]),
            mock.patch.object(self.main, "get_subtitle_service") as subtitle_service,
        ):
            subtitle_service.return_value.list_jobs.return_value = []
            items = self.main.worker_activity_items()

        self.assertEqual(items[0]["error"], failure_line)
