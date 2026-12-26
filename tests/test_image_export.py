"""Exercise the Windows Docker wrapper without touching an installed Docker engine."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows build wrapper")
class ImageExportTests(unittest.TestCase):
    def test_existing_archive_survives_build_and_save_failures(self):
        script = Path(__file__).resolve().parents[1] / "deploy/unraid-frontend/build_image.ps1"
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "docker.cmd").write_text(
                '@echo off\n'
                'if "%~1"=="info" exit /b 0\n'
                'if "%~1"=="build" exit /b %BUILD_RESULT%\n'
                'if "%~1"=="save" (\n'
                '  echo new>"%~3"\n'
                '  echo called>saved.txt\n'
                '  exit /b %SAVE_RESULT%\n'
                ')\n'
                'exit /b 1\n',
                encoding="ascii",
            )
            tar = work / "old backup.tar"
            tar.write_bytes(b"old")
            # Let Windows PowerShell load its own modules when invoked from PowerShell 7.
            env = os.environ.copy()
            env.pop("PSMODULEPATH", None)
            env["PATH"] = temp + os.pathsep + env["PATH"]
            for build, save in [(9, 0), (0, 8), (0, 0)]:
                with self.subTest(build=build, save=save):
                    result = subprocess.run(
                        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-File", str(script), "-ArchivePath", tar.name],
                        cwd=work, capture_output=True, timeout=30,
                        env={**env, "BUILD_RESULT": str(build), "SAVE_RESULT": str(save)},
                    )
                    self.assertEqual(result.returncode == 0, not (build or save), result.stderr)
                    self.assertEqual((work / "saved.txt").exists(), not build)
                    self.assertEqual(tar.read_bytes().strip(), b"old" if build or save else b"new")
                    self.assertFalse(list(work.glob(".tmp-image-*.tar")))
