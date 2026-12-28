"""A missing sidecar is not a failed download. Positive identity conflicts stay blocking."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from app.controller.jellyfin.playback import JellyfinPlayback
from app.controller.postprocessing import playback_metadata as metadata, standard, upgrade_files
from app.controller.subscriptions import standard_runner, stages, trial


class Sidecars(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.video = self.root / "AA-123.mp4"
        self.video.write_bytes(b"movie")
        self.uid = self.video.stat().st_uid
        self.nfo = self.video.with_suffix(".nfo")

    def test_fields_are_independent_and_mutable(self):
        for name in ("AA-123-poster.jpg", "thumb.jpg", "AA-123_fanart.jpg"):
            self.video.with_name(name).write_bytes(b"\xff\xd8\xffjpeg")
        for xml in ("", "<movie>", "<movie/>", "<!DOCTYPE movie><movie/>",
                    "<movie><title>Only title</title></movie>"):
            self.nfo.write_text(xml)
            self.assertEqual(metadata.observe(self.video, self.uid)["missing"], ["NFO"])
        self.nfo.write_text("<movie><num> aa123 </num><title>Translated</title></movie>")
        self.assertNotIn("missing", metadata.observe(self.video, self.uid))
        self.video.with_name("poster.jpg").write_bytes(b"ambiguous")
        self.video.with_name("thumb.jpg").write_bytes(b"invalid")
        self.assertEqual(metadata.observe(self.video, self.uid, summary=True), {"missing": ["海报", "缩略图"]})

    def test_placeholder_is_partial_but_an_edition_letter_is_significant(self):
        for placeholder in ("Unknown", "N/A", "暂无"):
            self.nfo.write_text(f"<movie><title>Title</title><num>{placeholder}</num></movie>", encoding="utf-8")
            self.assertIn("NFO", metadata.observe(self.video, self.uid)["missing"])
        for name, number in [("AA123V", "AA123R"), ("AA123R", "AA-123"), ("AA-123", "AA123V")]:
            target = self.video.with_stem(name)
            target.with_suffix(".nfo").write_text(f"<movie><num>{number}</num></movie>")
            with self.assertRaises(metadata.MetadataConflict):
                metadata.observe(target, self.uid)

    def test_mismatched_number_even_without_artwork(self):
        self.nfo.write_text("<movie><num>AA-123</num><num>BB-222</num></movie>")
        with self.assertRaisesRegex(metadata.MetadataConflict, "BB-222.*AA-123"):
            metadata.observe(self.video, self.uid)

    def test_untrusted_sidecars_cannot_identify_or_rewrite_media(self):
        self.nfo.write_text("<movie><num>BB-222</num></movie>")
        self.assertIn("NFO", metadata.observe(self.video, self.uid + 1)["missing"])
        self.nfo.unlink()
        os.link(self.video, self.nfo)
        self.assertIn("NFO", metadata.observe(self.video, self.uid)["missing"])
        self.assertEqual(self.video.read_bytes(), b"movie")


class PlaybackLookup(unittest.TestCase):
    def setUp(self):
        self.item = dict(Id="one", Path="/library/AA-123.mp4", Name="translated",
                         MediaSources=[dict(Path="/library/AA-123.mp4", Size=10,
                                            MediaStreams=[dict(Type="Video", Codec="H264")])],
                         UserData=dict(IsFavorite=False, PlaybackPositionTicks=0, Played=False))
        self.queries = []
        self.items = []
        self.recent = []

        def reply(request):
            params = request.url.params
            self.queries.append(params)
            rows = self.recent if "SortBy" in params else self.items
            return httpx.Response(200, json={"Items": rows, "TotalRecordCount": len(rows)})

        client = self.enterContext(httpx.Client(base_url="http://test", transport=httpx.MockTransport(reply)))
        self.gate = JellyfinPlayback(client, "AA-123", self.item["Path"], "user")

    def test_bound_item_uses_id_and_still_checks_path(self):
        self.items = [self.item]
        self.assertEqual(self.gate.lookup("one")["title"], "translated")
        self.assertEqual(self.queries[-1]["Ids"], "one")
        self.assertNotIn("SearchTerm", self.queries[-1])
        self.item["Path"] = "/other.mp4"
        with self.assertRaises(ValueError):
            self.gate.lookup("one")

    def test_deleted_id_is_not_rebound_to_a_new_item_at_the_same_path(self):
        self.recent = [self.item]
        with self.assertRaisesRegex(ValueError, "身份或路径"):
            self.gate.lookup("previous")
        self.recent.append(dict(self.item, Id="shadow", Path="/elsewhere"))
        with self.assertRaisesRegex(ValueError, "多个匹配条目"):
            self.gate.lookup(linked=True)

    def test_discovery_requires_unique_managed_path_and_source(self):
        self.items = [self.item, dict(self.item, Id="two", Path="/another.mp4", MediaSources=[])]
        with self.assertRaises(ValueError):
            self.gate.lookup()  # No relaxation before linking.
        self.assertEqual(self.gate.lookup(linked=True)["id"], "one")
        self.items.append(dict(self.item, Id="duplicate"))
        with self.assertRaises(ValueError):
            self.gate.lookup(linked=True)
        self.items = []
        self.recent = [self.item]
        self.assertEqual(self.gate.lookup(linked=True)["id"], "one")
        self.item["MediaSources"].append(self.item["MediaSources"][0])
        with self.assertRaises(ValueError):
            self.gate.lookup(linked=True)


@unittest.skipUnless(os.name == "posix", "Linux hardlinks and ownership")
class ResidentHandoff(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(standard, "ROOT", root))
        self.enterContext(patch.object(standard, "run_ffprobe", return_value={
            "streams": [{"codec_type": "video", "codec_name": "h264"}]}))
        self.enterContext(patch.object(trial, "check_settings", return_value={}))
        self.enterContext(patch.object(trial, "update", side_effect=lambda j, p, **kw: j.update(phase=p, **kw)))
        self.enterContext(patch.object(standard_runner.resident, "active", return_value=[]))
        self.job = dict(run="mmstd-" + "a" * 16, av="AA-123", source="AA-123.mp4", hash="b" * 40,
                        size=6, task="task", phase="metadata", message="", notified=False, linked_at=time.time())
        self.slot, self.product = standard.paths(self.job)
        self.slot.source.parent.mkdir(parents=True)
        self.slot.source.write_bytes(b"source")
        self.slot.target.parent.parent.mkdir(parents=True)
        self.job["record"] = standard.expose(self.slot, standard.plan(self.slot, self.job))
        self.nfo = self.slot.target.with_suffix(".nfo")
        self.runner = standard_runner.LibraryJob(Mock(), Mock(), Mock(), Mock(), self.job)
        self.task = dict(status="downloading", data={})
        self.gate = Mock()
        self.gate.lookup.return_value = dict(codec="h264", size=6, id="video", title="Other title", poster=False)

    def handoff(self):
        self.runner.metadata(self.slot, self.product, self.gate, self.task)

    def test_all_missing_then_updated_then_conflicting(self):
        self.handoff()
        self.assertEqual(self.job["phase"], "processing")
        self.assertEqual(self.runner.post.update_task.call_args.kwargs["status"], "waiting_worker")
        progress = stages.snapshot(self.job, self.task)
        self.assertEqual(progress["metadata_missing"], ["NFO", "海报", "缩略图", "背景图"])
        self.assertTrue(progress["original"])
        self.nfo.write_text("<movie><num>AA-123</num><title>New</title></movie>")
        rec = standard.refresh(self.slot, self.job["record"])
        self.assertNotIn("NFO", rec["metadata"]["missing"])
        self.nfo.write_text("<movie><num>BB-222</num></movie>")
        with self.assertRaises(metadata.MetadataConflict):
            standard.refresh(self.slot, rec)
        with self.assertRaises(metadata.MetadataConflict):
            upgrade_files._folder(self.slot, self.job)
        self.assertTrue(self.slot.target.samefile(self.slot.source))

    def test_artwork_and_title_changes_survive_refresh_and_upgrade(self):
        self.nfo.write_text("<movie><num>AA-123</num><title>Original</title></movie>")
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg"):
            self.slot.target.with_name(name).write_bytes(b"\xff\xd8\xffart")
        self.gate.notify.side_effect = [None, httpx.ReadTimeout("unavailable")]
        self.handoff()
        self.assertEqual(self.job["phase"], "processing")
        self.gate.notify.assert_called_with("video", images=True)
        self.slot.target.with_name("poster.jpg").write_bytes(b"\xff\xd8\xffchanged")
        self.nfo.write_text("<movie><num>AA-123</num><title>Changed</title><plot>New</plot></movie>")
        for rec in (standard.refresh(self.slot, self.job["record"]), upgrade_files._folder(self.slot, self.job)):
            self.assertEqual(rec["metadata"]["title"], "Changed")
            self.assertEqual(rec["owner"], self.job["record"]["owner"])
        (self.slot.target.parent / ".moviemuse-owner").write_text("x" * 32)
        with self.assertRaisesRegex(ValueError, "归属标记"):
            standard.refresh(self.slot, self.job["record"])

    def test_unconfirmed_playback_waits_and_wrong_video_does_not_advance(self):
        self.gate.lookup.return_value = None
        self.handoff()
        self.assertEqual(self.job["phase"], "metadata")
        self.assertIn("Jellyfin", self.job["message"])
        self.gate.lookup.return_value = dict(codec="h264", size=7, id="video")
        with self.assertRaisesRegex(ValueError, "原片识别异常"):
            self.handoff()
        self.runner.post.update_task.assert_not_called()

    def test_conflict_is_not_presented_as_an_incomplete_scrape(self):
        self.nfo.write_text("<movie><num>BB-222</num></movie>")
        with self.assertRaisesRegex(metadata.MetadataConflict, "BB-222"):
            self.handoff()
        self.runner.post.update_qb_torrent.assert_not_called()
        self.runner.post.update_task.assert_not_called()
