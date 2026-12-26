import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.shared import subtitle_service as subtitles
from app.shared import transcode as worker
from app.shared.runtime import worker_id
from app.shared.transcode_output import file_identity, publish_output, stage_command
from app.shared.transcode_store import TranscodeStore


class TranscodeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "data"
        self.source = self.root / "input video.mkv"
        self.source.write_bytes(b"test fixture")
        self.output = self.root / "output video.mkv"
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.data), MEDIA_DIRS=str(self.root),
                                     COMPUTE_ALLOWED_MEDIA_DIRS=str(self.root), TRANSCODE_FFMPEG_EXTRA=""))
        for name, value in (("transcode_jobs", {}), ("_store", None), ("_last_checkpoint", {})):
            self.enterContext(patch.object(worker, name, value))
        self.payload = {"job_id": "job", "task_id": "task", "input_path": str(self.source),
                        "output_path": str(self.output), "target_codec": "av1"}
        self.callback = Mock()

    def create(self, **fields):
        return worker.create_transcode_job({**self.payload, **fields}, on_local_result=self.callback, start=False)

    def restart(self):
        worker._store = None
        worker.initialize_transcode_jobs()
        return worker.transcode_job_snapshot("job")

    def test_device_identity_is_concurrent_persistent_and_separate_from_receipts(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = set(pool.map(lambda _: worker_id(), range(32)))
        self.assertEqual(len(ids), 1)
        device = ids.pop()
        self.assertEqual(self.create()["worker_id"], device)
        self.assertEqual(self.restart()["worker_id"], device)
        with patch.dict(os.environ, APP_DATA_DIR=str(self.root / "other")):
            self.assertNotEqual(worker_id(), device)
            with self.assertRaises(HTTPException) as raised:
                self.create(worker_id=device)
            self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(worker_id(), device)
        (self.data / "worker-id").write_text("damaged", encoding="ascii")
        with self.assertRaises(ValueError):
            worker_id()

    def test_completed_receipt_with_replaced_file_is_not_replayed(self):
        self.output.write_bytes(b"first")
        job = self.create()
        worker.set_transcode_job(job["id"], status="worker_done", publication=file_identity(self.output),
                                 output_sha256=hashlib.sha256(b"first").hexdigest())
        other = self.root / "other"
        other.write_bytes(b"other")
        os.replace(other, self.output)
        restored = self.restart()
        self.assertEqual(restored["status"], "failed")
        self.assertEqual(restored["error_code"], "worker_output_unconfirmed")
        self.assertEqual(self.output.read_bytes(), b"other")

    def check_moved_publication(self, contents, expected):
        from app.shared import av1_sampling
        from app.shared.av1_validation import DecodeVerifier, request_binding
        self.output.write_bytes(b"first")
        job = self.create()
        before = file_identity(self.output)
        worker.set_transcode_job(job["id"], status="worker_done", publication=before,
                                 output_sha256=hashlib.sha256(b"first").hexdigest())
        replacement = self.root / "moved"
        replacement.write_bytes(contents)
        os.utime(replacement, ns=(before["mtime_ns"],before["mtime_ns"]))
        os.replace(replacement,self.output)
        restored = self.restart()
        self.assertEqual(restored["status"],"failed")
        self.assertTrue(restored["publication_recheck"])
        device = restored["worker_id"]
        payload = dict(request_binding(restored,device),policy=av1_sampling.POLICY)
        verifier = DecodeVerifier()
        def submit():
            return verifier.request(worker.transcode_job_snapshot("job"),payload,device,[self.root],
                                    reconfirm=worker.reconfirm_publication)
        with self.assertRaises(HTTPException):
            verifier.request(dict(restored,publication_recheck=False),payload,device,[self.root])
        with self.assertRaises(HTTPException):
            verifier.request(restored,dict(payload,task_id="other"),device,[self.root])
        with patch.object(av1_sampling,"inspect_av1",return_value=None) as inspect:
            for _ in range(300):
                state = submit()
                if state["status"] not in ("running","busy"):break
                time.sleep(.01)
            self.assertEqual(state["status"],expected)
            self.assertEqual(inspect.call_count,int(expected=="verified"))
        current = self.restart()
        self.assertEqual(current["status"],"worker_done" if expected=="verified" else "failed")
        self.assertEqual(current["publication"],file_identity(self.output) if expected=="verified" else before)
        self.assertEqual(self.output.read_bytes(),contents)

    def test_verified_relocation_of_published_av1_after_restart(self):
        self.check_moved_publication(b"first","verified")

    def test_same_size_same_timestamp_wrong_content_not_recovered(self):
        self.check_moved_publication(b"other","failed")

    def test_simultaneous_submissions_queue_locally_and_cancel_before_spawning(self):
        release = threading.Event()
        full = threading.Event()
        started = []
        lock = threading.Lock()

        def launch(command):
            with lock:
                started.append(command)
                if len(started) == 2:
                    full.set()
            child = Mock()
            def read(_):
                release.wait(5)
                return b""

            child.stderr.read.side_effect = read
            child.poll.side_effect = lambda: 1 if release.is_set() else None
            child.wait.return_value = 1
            return child

        def submit(index):
            return worker.create_transcode_job(
                dict(self.payload, job_id=str(index), output_path=str(self.root / f"{index}.mkv"),
                     max_concurrency=100, worker_safe_transcode_max_workers=100),
                on_local_result=self.callback,
            )

        with (patch.object(worker, "_encoder_limit", return_value=2),
              patch.object(worker, "probe_video_duration", return_value=10),
              patch.object(worker, "_launch_ffmpeg", side_effect=launch)):
            try:
                with ThreadPoolExecutor(max_workers=6) as pool:
                    list(pool.map(submit, range(6)))
                self.assertTrue(full.wait(5))
                jobs = worker.transcode_jobs_payload()
                waiting = [item for item in jobs if item["status"] == "queued"]
                self.assertEqual(len(waiting), 4)
                self.assertEqual(len(started), 2)
                key = waiting[0]["id"]
                worker.start_transcode_job(key, self.callback)
                worker.cancel_transcode_job(key, "task")
            finally:
                release.set()
                self.wait_idle()
        self.assertEqual(len(started), 5)
        self.assertEqual(worker.transcode_job_snapshot(key)["status"], "cancelled")
        self.assertEqual(worker.transcode_inventory()["active"], 0)

    def wait_idle(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with worker.transcode_jobs_lock:
                if not worker._executing and not worker._waiting:
                    return
            time.sleep(0.01)
        self.fail("encoder queue did not drain")

    @unittest.skipUnless(os.name == "nt" and shutil.which("ffmpeg"), "Windows FFmpeg required")
    def test_worker_crash_kills_only_its_encoder_before_recovery(self):
        import _winapi

        # Capture the live process handle before the crash so PID reuse cannot fake a pass.
        script = """
import os,sys,time
from pathlib import Path
from app.shared import transcode as worker
from app.shared.runtime import worker_id
root=Path(os.environ['MEDIA_DIRS'])
(root / "input.mkv").write_bytes(b"test fixture")
worker.create_transcode_job({
    'job_id':'job', 'task_id':'task', 'input_path':str(root/'input.mkv'),
    'output_path':str(root/'output.mkv'), 'ffmpeg_mode':'custom',
    'ffmpeg_custom_template':'ffmpeg -nostdin -loglevel quiet -nostats -re -f lavfi -i testsrc2=size=128x96:rate=10 -t 20 -c:v mpeg4 -flush_packets 1 -cluster_time_limit 100 -metadata comment="{input}" "{output}"'
}, on_local_result=lambda *_:None)
for _ in range(500):
    with worker.transcode_jobs_lock:
        p=worker._transcode_processes.get('job')
        stage=Path(worker.transcode_jobs['job']['temporary_path']) if p else None
        if p and p.poll() is None and stage.is_file() and stage.stat().st_size:
            print(p.pid,flush=True)
            break
    time.sleep(.01)
else:
    raise RuntimeError(worker.transcode_job_snapshot('job').get('error'))
sys.stdin.readline()
os._exit(23)
"""
        with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW) as parent:
            try:
                line = parent.stdout.readline()
                self.assertTrue(line, parent.stderr.read() if not line else "")
                child = _winapi.OpenProcess(0x00100000, False, int(line))  # SYNCHRONIZE
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(child, 0), _winapi.WAIT_TIMEOUT)
                    parent.communicate(input="exit\n", timeout=6)
                    self.assertEqual(parent.returncode, 23)
                    self.assertEqual(_winapi.WaitForSingleObject(child, 3000), _winapi.WAIT_OBJECT_0)
                finally:
                    _winapi.CloseHandle(child)
            finally:
                if parent.poll() is None:
                    parent.kill()
        job = self.restart()
        self.assertEqual(job["error_code"], "worker_interrupted")
        self.assertTrue(Path(job["temporary_path"]).is_file())
        self.assertFalse(Path(job["output_path"]).exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_real_encoder_queue_starts_next_only_after_first_exits(self):
        def submit(key):
            return worker.create_transcode_job(
                dict(self.payload, job_id=key, output_path=str(self.root / (key + ".mkv")),
                     ffmpeg_mode="custom", ffmpeg_custom_template=(
                         'ffmpeg -nostdin -loglevel quiet -re -f lavfi -i testsrc2=size=128x96:rate=10 '
                         '-t 15 -c:v mpeg4 -metadata comment="{input}" "{output}"')),
                on_local_result=self.callback,
            )

        def running(key):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if worker.transcode_inventory().get("process_job_ids") == [key]:
                    with worker.transcode_jobs_lock:
                        return worker._transcode_processes[key]
                time.sleep(0.01)
            self.fail(f"{key} did not start")

        with (patch.object(worker, "_encoder_limit", return_value=1),
              patch.object(worker, "probe_video_duration", return_value=15)):
            try:
                submit("one")
                first = running("one")
                self.assertEqual(submit("two")["status"], "queued")
                self.assertEqual(worker.transcode_inventory()["process_job_ids"], ["one"])
                worker.cancel_transcode_job("one", "task")
                second = running("two")
                self.assertIsNotNone(first.poll())
                self.assertIsNone(second.poll())
            finally:
                for key in ("one", "two"):
                    if key in worker.transcode_jobs:
                        worker.cancel_transcode_job(key, "task")
                self.wait_idle()
        self.callback.assert_not_called()

    def test_process_exit_restores_inflight_without_relaunch_or_credentials(self):
        script = """
import json, os, sys
from app.shared import transcode as worker
from app.shared.runtime import worker_id
payload = json.loads(sys.argv[1])
for key in ("job", "waiting", "stopping", "stopped"):
    job = worker.create_transcode_job(dict(payload, job_id=key, output_path=payload["output_path"]+key),
                                      on_local_result=None, start=False)
    if key == "job":
        worker.set_transcode_job(key, status="running", progress=0.42, command=["private-command"])
    if key == "stopping":
        worker.set_transcode_job(key, status="cancelling")
    if key == "stopped":
        worker.cancel_transcode_job(key, "task")
os._exit(23)
"""
        payload = dict(self.payload, callback_token="private-token", callback_url="https://private-host",
                       ffmpeg_custom_template="private-template")
        result = subprocess.run([sys.executable, "-c", script, json.dumps(payload)], timeout=20)
        self.assertEqual(result.returncode, 23)
        with patch.object(worker, "start_transcode_job") as start:
            job = self.restart()
            self.assertEqual(job["progress"], 0.42)
            self.assertEqual(job["error_code"], "worker_interrupted")
            self.assertEqual(worker.transcode_job_snapshot("stopped")["status"], "cancelled")
            for key in ("job", "waiting", "stopping"):
                self.assertEqual(worker.transcode_job_snapshot(key)["status"], "failed")
            repeated = worker.create_transcode_job(dict(payload, output_path=str(self.output) + "job"),
                                                   on_local_result=self.callback)
            self.assertEqual(repeated, job)
            self.assertEqual(self.restart(), job)
            start.assert_not_called()
        self.assertNotIn(b"private-", worker._store.path.read_bytes())
        with self.assertRaises(HTTPException) as conflict:
            self.create(task_id="different")
        self.assertEqual(conflict.exception.status_code, 409)

    def test_registration_storage_failure_does_not_accept_or_start(self):
        with (patch.object(TranscodeStore, "save", side_effect=OSError("disk full")),
              patch.object(worker, "start_transcode_job") as start, self.assertRaises(HTTPException) as error):
            worker.create_transcode_job(self.payload, on_local_result=self.callback)
        self.assertEqual(error.exception.status_code, 503)
        start.assert_not_called()
        self.assertEqual(worker.transcode_jobs, {})

    def test_progress_is_throttled_and_cancelled_receipt_survives_bad_neighbor(self):
        self.create(callback_token="private")
        self.assertNotIn("callback_token", worker.transcode_jobs_payload()[0])
        with patch.object(worker._store, "save", wraps=worker._store.save) as save:
            worker.set_transcode_job("job", status="running")
            for index in range(50):
                worker.set_transcode_job("job", frame=index)
            self.assertEqual(save.call_count, 1)
            worker.cancel_transcode_job("job", "task")
        db = sqlite3.connect(worker._store.path)
        try:
            db.execute("INSERT INTO jobs VALUES ('broken', '{')")
            db.commit()
        finally:
            db.close()
        with self.assertLogs("app.shared.transcode_store", level="WARNING"):
            self.assertEqual(self.restart()["status"], "cancelled")

    def test_publication_crash_window_requires_exact_file_identity(self):
        for key in ("job", "missing", "unrelated"):
            output = self.root / (key + ".mkv")
            self.create(job_id=key, output_path=str(output))
            stage = self.root / (key + ".part")
            stage.write_bytes(b"verified")
            identity = file_identity(stage)
            worker.set_transcode_job(key, status="running", publication=identity, temporary_path=str(stage))
            if key == "job":
                publish_output(stage, output, identity)
            elif key == "unrelated":
                output.write_bytes(b"existing")
                os.utime(output, ns=(identity["mtime_ns"], identity["mtime_ns"]))
        self.assertEqual(self.restart()["status"], "worker_done")
        self.assertEqual(self.restart()["progress_percent"], 100)
        for key in ("missing", "unrelated"):
            self.assertEqual(worker.transcode_job_snapshot(key)["status"], "failed")
            self.assertTrue((self.root / (key + ".part")).exists())
        self.assertEqual((self.root / "unrelated.mkv").read_bytes(), b"existing")

    def run_fake(self, *, duration=10, returncode=0, during_probe=None):
        self.create()
        process = Mock(stderr=io.BytesIO(b""))
        process.poll.return_value = process.wait.return_value = returncode

        def launch(command, **kwargs):
            self.assertNotIn(str(self.output), command)
            self.assertIn("-n", command)
            self.assertNotIn("-y", command)
            temporary = Path(command[-1])
            self.assertEqual(temporary.suffix, ".part")
            self.assertEqual(temporary.parent, self.output.parent)
            temporary.write_bytes(b"x" * 5000)
            return process

        def probe(path):
            if during_probe:
                during_probe()
            return {"format": {"duration": duration}, "streams": [
                {"codec_type": "video", "codec_name": "av1", "width": 192, "height": 108}]}

        with (patch.object(worker, "probe_video_duration", return_value=10),
              patch.object(worker, "run_ffprobe", side_effect=probe),
              patch.object(worker, "_launch_ffmpeg", side_effect=launch)):
            worker.run_transcode_job_background("job", self.callback)
        return worker.transcode_job_snapshot("job")

    def test_truncated_video_despite_success_exit_is_not_published(self):
        job = self.run_fake(duration=2)
        self.assertEqual(job["error_code"], "invalid_output")
        self.assertEqual(self.callback.call_args.args[1]["status"], "failed")
        self.assertFalse(self.output.exists())
        self.assertTrue(Path(job["temporary_path"]).exists())
        self.assertEqual(self.restart()["status"], "failed")

    def test_nonzero_exit_only_leaves_private_partial(self):
        job = self.run_fake(returncode=1)
        self.assertEqual(job["returncode"], 1)
        self.assertTrue(Path(job["temporary_path"]).exists())
        self.assertFalse(self.output.exists())

    def test_target_conflict_before_launch(self):
        self.create()
        with self.assertRaises(HTTPException) as error:
            self.create(job_id="other")
        self.assertEqual(error.exception.status_code, 409)
        self.output.write_bytes(b"keep")
        with patch.object(worker, "_launch_ffmpeg") as spawn:
            worker.run_transcode_job_background("job", self.callback)
            spawn.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"keep")
        self.assertEqual(self.restart()["error_code"], "output_conflict")

    def test_checkpoint_failure_prevents_publication(self):
        save = TranscodeStore.save

        def fail_manifest(store, job, removed=None):
            if job["status"] == "running" and job.get("publication"):
                raise OSError("disk full")
            return save(store, job, removed)

        with patch.object(TranscodeStore, "save", fail_manifest):
            job = self.run_fake()
        self.assertEqual(job["status"], "failed")
        self.assertFalse(self.output.exists())
        self.assertTrue(Path(job["temporary_path"]).exists())
        self.assertEqual(self.restart()["status"], "failed")

    def test_late_conflict_preserves_both_files(self):
        job = self.run_fake(during_probe=lambda: self.output.write_bytes(b"other writer"))
        self.assertEqual(job["error_code"], "output_conflict")
        self.assertEqual(self.output.read_bytes(), b"other writer")
        self.assertTrue(Path(job["temporary_path"]).exists())

    def test_cancel_during_validation_never_publishes_or_calls_back(self):
        job = self.run_fake(during_probe=lambda: worker.cancel_transcode_job("job", "task"))
        self.assertEqual(job["status"], "cancelled")
        self.callback.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.restart()["status"], "cancelled")

    @unittest.skipUnless(os.name == "nt" and shutil.which("ffmpeg"), "Windows FFmpeg process resolution")
    def test_windows_encoder_uses_same_executable_as_readiness(self):
        from app.shared.windows_encoder import WindowsEncoder
        expected = shutil.which("ffmpeg")
        with patch.dict(os.environ, FFMPEG_BIN=expected):
            child = WindowsEncoder(["ffmpeg", "-nostdin"])
            self.assertTrue(os.path.samefile(child.args[0], expected))
            with child.stderr as stream:
                banner = stream.readline()
                stream.read()
            child.wait(timeout=10)
        actual = subprocess.run([expected, "-version"], capture_output=True, timeout=10, check=True)
        self.assertEqual(banner.strip(), actual.stdout.splitlines()[0].strip())

    def test_nvdec_filter_failure_retries_software_decode_in_the_same_worker_slot(self):
        self.create()
        calls = []

        def launch(command):
            calls.append(command)
            stage = Path(command[-1])
            self.assertFalse(stage.exists())
            self.assertNotEqual(stage, self.source)
            self.assertNotEqual(stage, self.output)
            stage.write_bytes((b"x" if len(calls) == 1 else b"y") * 5000)
            process = Mock(stderr=io.BytesIO(b"Error reinitializing filters!\n" if len(calls) == 1 else b""))
            process.poll.return_value = process.wait.return_value = -40 if len(calls) == 1 else 0
            return process

        probe = {"format": {"duration": 20}, "streams": [
            {"codec_type": "video", "codec_name": "av1", "width": 1920, "height": 1080}]}
        options = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        with (patch.object(worker, "probe_video_duration", return_value=20),
              patch.object(worker, "run_ffprobe", return_value=probe),
              patch("app.shared.ffmpeg._nvdec_options", return_value=options),
              patch.object(worker, "_launch_ffmpeg", side_effect=launch)):
            worker.run_transcode_job_background("job", self.callback)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][4:8], options)
        self.assertEqual(calls[1], calls[0][:4] + calls[0][8:])
        self.callback.assert_called_once()
        self.assertEqual(self.callback.call_args.args[1]["status"], "worker_done")
        self.assertEqual(self.output.read_bytes(), b"y" * 5000)
        self.assertEqual(self.source.read_bytes(), b"test fixture")
        self.assertTrue(worker.transcode_job_snapshot("job")["decode_fallback"])

    def test_nvdec_fallback_never_rewrites_custom_commands_or_retries_disk_errors(self):
        command = ["ffmpeg", "-n", "-hide_banner", "-nostdin", "-hwaccel", "cuda", "-hwaccel_output_format",
                   "cuda", "-i", "input", "output"]
        self.assertIsNone(worker._retry_without_nvdec(command, {}, "No space left on device"))
        self.assertIsNone(worker._retry_without_nvdec(command, {"ffmpeg_custom_enabled": True},
                                                     "Error reinitializing filters!"))
        fallback = worker._retry_without_nvdec(command, {}, "Error reinitializing filters!")
        self.assertIsNone(worker._retry_without_nvdec(fallback, {}, "Error reinitializing filters!"))

    def test_nvdec_only_changes_input_options_for_compatible_nvenc_jobs(self):
        video = dict(codec_type="video", codec_name="hevc", width=3840, height=2160,
                     field_order="progressive", pix_fmt="yuv420p10le")
        job = {**self.payload, "target_codec": "av1", "target_encoder": "av1_nvenc"}
        with patch.dict(os.environ, MOVIEMUSE_NVDEC="0", TRANSCODE_FFMPEG_EXTRA=""):
            default = worker.transcode_ffmpeg_command(job)
        with (patch.dict(os.environ, MOVIEMUSE_NVDEC="1", TRANSCODE_FFMPEG_EXTRA=""),
              patch("app.shared.ffmpeg.run_ffprobe", return_value={"streams": [video]}) as probe):
            accelerated = worker.transcode_ffmpeg_command(job)
            idx = default.index("-i")
            self.assertEqual(accelerated, default[:idx] + ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
                             + default[idx:])
            for updates in ({"codec_name": "h264"}, {"codec_name": "vp9"}, {"field_order": "tt"},
                            {"side_data_list": [{"rotation": 90}]}, {"width": 7000}, {"pix_fmt": "yuv444p"}):
                probe.return_value = {"streams": [{**video, **updates}]}
                self.assertEqual(worker.transcode_ffmpeg_command(job), default)
            probe.return_value = {"streams": [video, video]}
            self.assertEqual(worker.transcode_ffmpeg_command(job), default)
            probe.side_effect = OSError("unreadable")
            self.assertEqual(worker.transcode_ffmpeg_command(job), default)

    def test_template_keeps_unc_share_and_spaces_as_single_arguments(self):
        source = r"\\server\video folder\input.mkv"
        temporary = r"\\server\video folder\.moviemuse-id.part"
        args = worker.transcode_ffmpeg_command({
            "input_path": source, "output_path": temporary, "ffmpeg_custom_enabled": True,
            "ffmpeg_custom_template": 'ffmpeg -i "{input}" "{output}"',
        })
        self.assertEqual(args, ["ffmpeg", "-i", source, temporary])

    def test_custom_template_uses_configured_ffmpeg_with_exe_and_spaces(self):
        binary = str(self.root / "FFmpeg Tools" / "ffmpeg.exe")
        with patch.dict(os.environ, FFMPEG_BIN=binary):
            args = worker.transcode_ffmpeg_command({
                "input_path": "source", "output_path": "target", "ffmpeg_custom_enabled": True,
                "ffmpeg_custom_template": 'ffmpeg -i "{input}" "{output}"',
            })
        self.assertEqual(args, [binary, "-i", "source", "target"])

    def test_extra_arguments_do_not_duplicate_target(self):
        with patch.dict(os.environ, TRANSCODE_FFMPEG_EXTRA="-threads 2"):
            args = worker.transcode_ffmpeg_command({**self.payload, "output_path": "temp.part"})
        command = stage_command(args, Path("temp.part"), Path("movie.mp4"))
        self.assertEqual(command[-5:], ["-threads", "2", "-f", "mp4", "temp.part"])
        self.assertEqual(command.count("temp.part"), 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    def test_real_ffmpeg_custom_template_then_lost_callback(self):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=12",
                        "-t", "2", "-c:v", "mpeg4", "-y", str(self.source)], check=True, timeout=20)
        self.create(target_codec="h265", ffmpeg_mode="custom", ffmpeg_custom_template=(
            'ffmpeg -nostdin -loglevel error -i "{input}" -c:v libx265 -preset ultrafast '
            '-x265-params pools=1 -an "{output}" -y'))
        self.callback.side_effect = RuntimeError("controller offline")
        worker.run_transcode_job_background("job", self.callback)
        job = worker.transcode_job_snapshot("job")
        self.assertEqual(job["status"], "worker_done", job.get("stderr_tail") or job.get("error"))
        self.assertTrue(self.output.is_file())
        self.assertFalse(Path(job["temporary_path"]).exists())
        self.assertEqual(job["callback_error"], "controller offline")
        self.assertEqual(job["timestamp_copy"]["target_path"], str(self.output))
        self.assertEqual(self.callback.call_args.args[1]["output_path"], str(self.output))
        digest = hashlib.sha256(self.output.read_bytes()).hexdigest()
        self.assertEqual(self.callback.call_args.args[1]["output_sha256"], digest)
        self.assertEqual(self.callback.call_args.args[1]["worker_id"], worker_id())
        self.assertEqual(worker.public_transcode_job(self.restart())["output_sha256"], digest)
        self.assertEqual(self.restart()["status"], "worker_done")


class SubtitleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.service = subtitles.SubtitleService.__new__(subtitles.SubtitleService)
        self.service.settings = Mock(data_dir=self.root)
        self.service.jobs_path = self.root / "subtitle_jobs.json"
        self.service.jobs = {}

    def test_one_malformed_record_does_not_discard_rest_and_interrupt_is_persisted(self):
        job = subtitles.SubtitleJob("j", "video", "output", None, "zh", "small", True, status="translating")
        rows = [None, asdict(job), dict(asdict(job), id="done", status="completed")]
        self.service.jobs_path.write_text(json.dumps(rows), encoding="utf-8")
        with self.assertLogs("app.shared.subtitle_service", level="WARNING"):
            self.service._load_jobs()
        saved = {item["id"]: item for item in json.loads(self.service.jobs_path.read_text(encoding="utf-8"))}
        self.assertEqual(saved["j"]["status"], "failed")
        self.assertTrue(saved["j"]["finished_at"])
        self.assertEqual(saved["done"]["status"], "completed")

    def test_empty_transcription_or_translation_preserves_subtitles(self):
        for writer in (subtitles.write_srt, subtitles.write_vtt):
            path = self.root / "subtitle"
            path.write_bytes(b"previous")
            with self.assertRaises(ValueError):
                writer(path, [])
            with self.assertRaises(ValueError):
                writer(path, [subtitles.SubtitleSegment(0, 1, "source")], translated=True)
            self.assertEqual(path.read_bytes(), b"previous")

    def test_failed_atomic_replace_keeps_previous_job_list_and_subtitles(self):
        segments = [subtitles.SubtitleSegment(0, 1, "new")]
        for name, write in [("subtitle_jobs.json", lambda _: self.service._save_jobs_locked()),
                            ("movie.srt", lambda dest: subtitles.write_srt(dest, segments)),
                            ("movie.vtt", lambda dest: subtitles.write_vtt(dest, segments))]:
            path = self.root / name
            path.write_bytes(b"previous")
            with patch.object(os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
                write(path)
            self.assertEqual(path.read_bytes(), b"previous")
