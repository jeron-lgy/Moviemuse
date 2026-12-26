"""Headers and sizes can match even when an interrupted copy is missing its tail."""

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.shared.ffmpeg import probe_video_end, run_ffprobe
from app.shared.transcode_output import check_video_streams


class VideoTailTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "sample with spaces.mkv"
        self.path.write_bytes(bytes(8192))
        self.probe = {
            "format": {"format_name": "matroska,webm", "duration": "7071.766"},
            "streams": [{"index": 3, "codec_type": "video", "codec_name": "av1", "width": 1920, "height": 1080}],
        }

    def test_truncated_at_4400_seconds_despite_full_header(self):
        with patch("app.shared.transcode_output.probe_video_end", return_value=4400.496) as probe:
            result = check_video_streams(self.path, self.probe, "av1", lambda: 7071.766)
        self.assertFalse(result["ok"])
        self.assertEqual(result["last_video_timestamp"], 4400.496)
        probe.assert_called_once_with(self.path, 3, 7071.766)

    def test_video_stream_clock_takes_precedence_over_longer_audio(self):
        self.probe["streams"][0].update(start_time="2.5", duration="7050")
        with patch("app.shared.transcode_output.probe_video_end", return_value=7052.50) as probe:
            result = check_video_streams(self.path, self.probe, "av1", lambda: 7071.766)
        self.assertTrue(result["ok"])
        probe.assert_called_once_with(self.path, 3, 7052.5)

    def test_probe_errors_cannot_look_like_success(self):
        with (patch("app.shared.ffmpeg.find_ffprobe", return_value="ffprobe"),
              patch("app.shared.ffmpeg.subprocess.run") as run):
            run.return_value = subprocess.CompletedProcess([], 0, '{"packets":[{"pts_time":"7071.75"}]}',
                                                          "File ended prematurely")
            self.assertFalse(check_video_streams(self.path, self.probe, "av1", lambda: 7071.766)["ok"])
            run.return_value = subprocess.CompletedProcess([], 0, '{"packets":[{"pts_time":"NaN"}]}', "")
            with self.assertRaises(RuntimeError):
                probe_video_end(self.path, 3, 7071.766)
            run.side_effect = subprocess.TimeoutExpired("ffprobe", 40)
            self.assertFalse(check_video_streams(self.path, self.probe, "av1", lambda: 7071.766)["ok"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_actual_matroska_header_survives_partial_copy_but_verification_fails(self):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24",
             "-t", "12", "-c:v", "mpeg4", "-g", "24", "-an", "-y", str(self.path)],
            check=True, timeout=30, capture_output=True,
        )
        header = run_ffprobe(self.path)
        self.assertTrue(check_video_streams(self.path, header, "", lambda: 12)["ok"])
        with self.path.open("r+b") as output:
            output.truncate(self.path.stat().st_size // 2)
        partial = run_ffprobe(self.path)
        self.assertEqual(partial["format"]["duration"], header["format"]["duration"])
        self.assertFalse(check_video_streams(self.path, partial, "", lambda: 12)["ok"])
