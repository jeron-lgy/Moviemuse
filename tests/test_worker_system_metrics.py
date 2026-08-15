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
