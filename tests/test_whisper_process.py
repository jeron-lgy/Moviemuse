from __future__ import annotations

import os
import unittest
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
