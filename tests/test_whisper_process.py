from __future__ import annotations

import importlib.util
import os
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.shared import whisper_process as speech
from app.shared.subtitle_service import SubtitleSegment


def emit_transcript(pipe, model_args, path, language):
    with pipe:
        pipe.send(("progress", (1.5, 4.5)))
        pipe.send(("result", ([SubtitleSegment(0.25, 1.5, "你好", timing_from_words=True)], 4.5, language)))


def crash(pipe, *_args):
    pipe.send(("progress", (0.5, 4.5)))
    os._exit(3)


def fail(pipe, *_args):
    pipe.send(("error", "视频无法解码"))


class WhisperProcessTests(unittest.TestCase):
    def test_sparse_audio_preserves_first_pass_and_rejects_noisy_or_disjoint_words(self):
        def item(text, start, end, score=-0.4):
            return SimpleNamespace(text=text, start=start, end=end, avg_logprob=score, no_speech_prob=0.05,
                                   compression_ratio=1.0, words=[SimpleNamespace(start=start, end=end)])

        model = mock.Mock()
        info = SimpleNamespace(duration=3000, language="ja", language_probability=0.98)
        gap = item("错误", 2010, 2011)
        gap.words.append(SimpleNamespace(start=2016, end=2017))
        model.transcribe.side_effect = [
            ([item("原文", 100, 102)], info),
            ([item("替换", 99, 101), item("噪音", 1600, 1601, -1.2), item("过长", 1700, 1900),
              gap, item("后半段", 2050, 2053)], info),
        ]
        result = speech.recognize(model, mock.sentinel.samples, None, mock.Mock(), lambda: False)
        self.assertEqual([(x.start, x.text) for x in result[0]], [(100, "原文"), (2050, "后半段")])
        self.assertEqual(model.transcribe.call_args.kwargs["language"], "ja")
        self.assertEqual(model.transcribe.call_args.kwargs["vad_parameters"]["threshold"], 0.32)

    def test_low_confidence_or_complete_recordings_do_not_retry(self):
        for probability, end in [(0.4, 400), (0.97, 2600)]:
            model = mock.Mock()
            model.transcribe.return_value = ([SimpleNamespace(text="原文", start=end - 1, end=end, words=[])],
                                             SimpleNamespace(duration=3000, language="ja", language_probability=probability))
            speech.recognize(model, mock.sentinel.samples, None, mock.Mock(), lambda: False)
            model.transcribe.assert_called_once()

    def test_audio_clock_accounts_for_delay_and_prefers_track_duration(self):
        probe = {"format": {"start_time": "2", "duration": "100"},
                 "streams": [{"codec_type": "video"}, {"codec_type": "audio", "start_time": "3", "duration": "95"}]}
        self.assertEqual(speech._audio_duration(probe), 96)
        probe["streams"][1]["duration"] = "N/A"
        self.assertEqual(speech._audio_duration(probe), 100)
        with self.assertRaisesRegex(RuntimeError, "音轨"):
            speech._audio_duration({"streams": [{"codec_type": "video"}]})

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and importlib.util.find_spec("numpy"),
                         "Worker FFmpeg and NumPy required")
    def test_decode_checks_full_clock_and_delivers_normalized_mono(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "音频 test.wav"
            with wave.open(str(file), "wb") as writer:
                writer.setparams((2, 2, 8000, 0, "NONE", ""))
                writer.writeframes(b"\x00\x40\x00\x40" * 8000)
            pcm = speech.decode_audio(str(file))
            self.assertEqual(pcm.shape, (16000,))
            self.assertEqual(str(pcm.dtype), "float32")
            self.assertAlmostEqual(float(pcm[-100]), 0.5, places=3)
            with mock.patch.object(speech, "_audio_duration", return_value=8.0):
                with self.assertRaisesRegex(RuntimeError, "时长不匹配"):
                    speech.decode_audio(str(file))

    def test_worker_passes_checked_samples_to_the_model(self):
        model = mock.Mock()
        model.transcribe.return_value = ([], mock.Mock(duration=6.0, language="ja"))
        pipe = mock.MagicMock()
        with mock.patch.object(speech, "load_model", return_value=model), \
                mock.patch.object(speech, "decode_audio", return_value=mock.sentinel.samples) as decoder:
            speech._child(pipe, (), "example.mkv", None)
        decoder.assert_called_once_with("example.mkv")
        self.assertIs(model.transcribe.call_args.args[0], mock.sentinel.samples)
        pipe.send.assert_called_once_with(("result", ([], 6.0, "ja")))

    def run_child(self, target, progress, cancel=lambda: False):
        with mock.patch.object(speech, "_child", target):
            return speech.recognize_in_child((), "sample.mp4", "zh", progress, cancel)

    def test_returns_only_a_complete_transcript(self):
        progress = mock.Mock()
        segments, duration, language = self.run_child(emit_transcript, progress)
        self.assertEqual((duration, language), (4.5, "zh"))
        self.assertEqual(segments, [SubtitleSegment(0.25, 1.5, "你好", timing_from_words=True)])
        progress.assert_called_once_with(1.5, 4.5)

    def test_crash_is_retried_once_and_cannot_publish_partial_output(self):
        progress = mock.Mock()
        with self.assertLogs(speech.__name__, "WARNING"):
            with self.assertRaisesRegex(speech.RecognitionInterrupted, "退出码 3"):
                self.run_child(crash, progress)
        self.assertEqual(progress.call_count, 2)

    def test_regular_errors_propagate_without_retrying(self):
        with mock.patch.object(speech, "_run_once", wraps=speech._run_once) as run:
            with self.assertRaisesRegex(RuntimeError, "无法解码"):
                self.run_child(fail, mock.Mock())
            self.assertEqual(run.call_count, 1)

    def test_cancel_stops_recognition_without_a_retry(self):
        progress = mock.Mock()
        self.assertIsNone(self.run_child(emit_transcript, progress, lambda: True))
        progress.assert_not_called()
