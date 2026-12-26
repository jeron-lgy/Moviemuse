import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.shared import av1_sampling as sample
from app.shared.av1_validation import DecodeVerifier, request_binding
from app.shared.transcode_output import file_identity, output_digest


class Adaptive(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.product = self.folder / "tiny.mkv"
        self.product.write_bytes(b"product")
        self.clock = self.enterContext(patch.object(sample, "media_clock", return_value=(360, 24)))
        self.devices = self.enterContext(patch.object(sample, "devices", return_value=(["nvdec"], "", ["driver"])))
        self.enterContext(patch.object(sample, "profile_path", return_value=self.folder / "profile"))
        self.decode = self.enterContext(patch.object(sample, "decode", return_value=288))
        self.receipt = {}

    def inspect(self, profile="settings"):
        signature = sample.inspect_av1(self.product, profile, self.receipt.update)
        if signature:
            sample.remember(signature)
        return self.receipt

    def test_windows_and_new_environment(self):
        self.assertEqual(sample.windows(12), [(0, 12)])
        self.assertEqual(sample.windows(360), [(0,12),(174,12),(348,12)])
        self.assertEqual(self.inspect()["reason"], "new_profile")
        self.assertEqual(self.decode.call_count, 4)
        self.assertEqual(self.inspect()["mode"], "sample")
        self.assertEqual(self.decode.call_count, 7)
        self.devices.return_value = (["nvdec"], "", ["other"])
        self.assertEqual(self.inspect()["mode"], "full")
        self.assertEqual(self.inspect("changed")["mode"], "full")
        self.assertNotEqual(sample.encoder_profile(dict(crf=20)), sample.encoder_profile(dict(crf=28)))

    def test_device_unavailable_and_busy(self):
        self.inspect()
        self.decode.side_effect = [sample.DeviceUnavailable(), 284, 288, 281]
        self.assertEqual(self.inspect()["decoder"], "cpu")
        self.assertEqual(self.receipt["mode"], "sample")
        self.assertEqual(self.receipt["fallback"], "unavailable")
        self.decode.side_effect = None
        self.devices.return_value = ([], "busy", ["driver"])
        self.assertEqual(self.inspect()["decoder"], "cpu")
        self.assertEqual(self.receipt["fallback"], "busy")

    def test_profile_history_is_bounded_and_resets_with_driver(self):
        legacy = sample.fingerprint([sample.POLICY, "legacy", ["driver"]])
        sample.profile_path().write_text(json.dumps({"profile": legacy}))
        self.assertEqual(self.inspect("legacy")["mode"], "sample")
        self.assertEqual(self.inspect("new")["mode"], "full")
        self.assertEqual(self.inspect("legacy")["mode"], "sample")
        self.assertEqual(self.inspect("new")["mode"], "sample")
        for n in range(7):
            self.assertEqual(self.inspect("setting-" + str(n))["mode"], "full")
        self.assertEqual(self.inspect("legacy")["mode"], "full")
        self.assertEqual(len(json.loads(sample.profile_path().read_bytes())["profiles"]), 8)
        self.devices.return_value = (["nvdec"], "", ["other"])
        self.assertEqual(self.inspect("legacy")["mode"], "full")
        self.assertEqual(len(json.loads(sample.profile_path().read_bytes())["profiles"]), 1)
        self.devices.return_value = (["nvdec"], "", ["driver"])
        self.assertEqual(self.inspect("legacy")["mode"], "full")
        for bad in ("[]", "null", "{", '{"profile":123}'):
            sample.profile_path().write_text(bad)
            self.assertEqual(self.inspect("legacy")["mode"], "full")

    def test_digest_progress_and_live_activity_do_not_disclose_binding(self):
        self.product.write_bytes(b"a" * (8 * 1024 * 1024))
        values = []
        digest = output_digest(self.product, progress=values.append)
        self.assertEqual(values, [.5, .999])
        job = dict(id="a"*32, status="worker_done", task_id="t", worker_id="w", target_codec="av1",
                   output_sha256=digest, output_path=str(self.product), publication=file_identity(self.product))
        verifier = DecodeVerifier()
        payload = dict(request_binding(job,"w"), policy=sample.POLICY)
        seen = threading.Event()
        release = threading.Event()
        def hold(path, *, progress):
            progress(.31)
            seen.set()
            release.wait(5)
            return digest
        with patch("app.shared.av1_validation.output_digest", side_effect=hold):
            try:
                self.assertIsNone(verifier.activity())
                self.assertEqual(verifier.request(job, payload, "w", [self.folder])["status"], "running")
                self.assertTrue(seen.wait(4))
                current = verifier.activity()
                self.assertEqual(set(current), {"mode", "progress", "started_at", "job_id"})
                self.assertEqual(current["mode"], "checksum")
                self.assertEqual(current["progress"], .31)
                self.assertEqual(verifier.request(job, payload, "w", [self.folder])["progress"], .31)
            finally:
                release.set()
            for _ in range(200):
                if verifier.activity() is None:
                    break
                time.sleep(.01)
        self.assertIsNone(verifier.activity())
        self.assertEqual(verifier.request(job, payload, "w", [self.folder])["status"], "verified")

    def test_corruption_escalates_each_position_and_blocks_on_full_failure(self):
        self.inspect()
        for n in range(3):
            with self.subTest(n=n):
                self.decode.side_effect = [288]*n+[ValueError(), ValueError()]
                with self.assertRaises(ValueError):
                    self.inspect()
                self.assertEqual(self.receipt["mode"], "full")
                self.assertEqual(self.receipt["decoder"], "cpu")
                self.assertEqual(self.receipt["reason"], "sample_error")
                self.decode.side_effect = [288]*n+[ValueError(), 8000]
                self.assertEqual(self.inspect()["frames"], 8000)

    def test_request_remains_job_bound_and_full_client_cannot_reuse_sample(self):
        self.inspect()
        job = dict(id="a"*32, status="worker_done", task_id="t", worker_id="w", target_codec="av1",
                   output_sha256=output_digest(self.product), output_path=str(self.product),
                   publication=file_identity(self.product), encoder_profile="settings")
        verifier = DecodeVerifier()
        original = request_binding(job,"w")
        adaptive = dict(original, policy=sample.POLICY)
        def request(payload):
            return verifier.request(job, payload, "w", [self.folder])
        with self.assertRaises(HTTPException):
            request(dict(adaptive, output_path="other"))
        def wait(payload):
            for i in range(200):
                r = request(payload)
                if r["status"] not in ("running", "busy"):
                    return r
                time.sleep(.01)
            self.fail("inspection did not complete")
        self.assertEqual(wait(adaptive)["mode"], "sample")
        with patch("app.shared.av1_validation.decode_file") as full:
            self.assertEqual(wait(original)["mode"], "full")
            full.assert_called_once()
        self.product.write_bytes(b"replaced"[:7])
        self.assertEqual(wait(adaptive)["status"], "failed")


class DecoderOutput(unittest.TestCase):
    def test_no_error_text_continuation_or_partial_success(self):
        for text,code,expected in [
            (b"frame=10\nout_time_us=12000000\nprogress=end\n", 0, ValueError),
            (b"frame=299\nout_time_us=12000000\nprogress=continue\n", 0, ValueError),
            (b"frame=299\nout_time_us=1200000\nprogress=end\n", 0, ValueError),
            (b"No device available for decoder\n", 1, sample.DeviceUnavailable),
            (b"corrupt input\nframe=299\nout_time_us=12000000\nprogress=end\n", 0, ValueError),
        ]:
            proc = Mock(stderr=io.BytesIO(text))
            proc.wait.return_value = code
            with patch("app.shared.transcode._launch_ffmpeg",return_value=proc), self.assertRaises(expected):
                sample.decode(Path("output.mp4"), 12, 25, "nvdec", 0)
