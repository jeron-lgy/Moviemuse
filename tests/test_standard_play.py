"""No media mounts or live connections."""
import unittest
from unittest.mock import Mock, patch

from app.controller.subscriptions import trial
from devtools import standard_play


class StandardPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(standard=True, run="mmdev-" + "a" * 16, source="folder/ABC-123.MP4",
                         av="ABC-123", task="new", hash="a" * 40)

    def test_stable_paths_and_independent_working_copy(self):
        source, target, staged, product = map(lambda p: p.as_posix(), standard_play.checked_paths(self.plan))
        self.assertEqual(source, "/media/moviemuse/downloads/" + self.plan["run"] + "/folder/ABC-123.MP4")
        self.assertEqual(target, "/media/moviemuse/library/ABC-123/ABC-123.mp4")
        self.assertEqual(staged, "/sandbox/input/" + self.plan["run"] + "/ABC-123.mp4")
        self.assertEqual(product, "/sandbox/output/ABC-123/ABC-123.mp4")

    def test_invalid_source_or_run_never_produces_a_plan(self):
        for source in ("../ABC-123.mp4", "/existing.mp4", "C:/existing.mp4", "nested\\other.mp4",
                       "./a.mp4", "a//b.mp4", "a.mp4.part", "a\nb.mp4"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                standard_play.checked_paths(dict(self.plan, source=source))
        for other in ({"run": "../other"}, {"av": "ABC-123/sub"}, {"av": "ABC-１２３"}):
            with self.assertRaises(ValueError):
                standard_play.checked_paths({**self.plan, **other})

    def test_cross_process_ownership_rechecked(self):
        services = Mock()
        post = services.postprocess()
        task = dict(id="new", task_type="subscription", av_id="ABC-123", torrent_hash=self.plan["hash"])
        post.get_task.return_value = task
        post.get_qb_torrent.return_value = {"task_id": "new"}
        rows = [{"id": "ABC-123", "qb_hash": self.plan["hash"]}]
        services.subscriptions().get_subscribed_av.return_value = rows
        with patch.object(trial, "standard_state", return_value=dict(self.plan)) as state:
            self.assertEqual(standard_play.owned(services, self.plan), task)
            state.return_value["task"] = "previous"
            with self.assertRaises(ValueError):
                standard_play.owned(services, self.plan)
            state.return_value["task"] = "new"
            rows[0]["qb_hash"] = "different"
            with self.assertRaises(ValueError):
                standard_play.owned(services, self.plan)
