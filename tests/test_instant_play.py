"""No real torrent client, user data, network or library mounts."""
import base64
import errno
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from app.controller.jellyfin.playback import JellyfinPlayback
from app.controller.postprocessing import instant_play as playback
from devtools import instant_play as trial


class PlaybackLinkTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = root / "downloads" / "download.mp4"
        self.target = root / "library" / "new" / "play.mp4"
        self.output = root / "av1.mp4"
        self.source.parent.mkdir()
        self.target.parent.parent.mkdir()
        self.source.write_bytes(b"original")
        self.output.write_bytes(b"verified AV1")
        self.sha = playback.output_digest(self.source)
        self.digest = playback.output_digest(self.output)
        self.slot = playback.PlaybackLink(self.source, self.target)
        self.validate = self.enterContext(patch.object(playback, "validate_av1"))

    def test_no_cross_device_copy_fallback(self):
        with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(OSError):
                self.slot.expose(self.sha)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.stat().st_nlink, 1)

    def test_no_overwrite_or_adoption(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"foreign")
        with self.assertRaises(FileExistsError):
            self.slot.expose(self.sha)
        self.assertEqual(self.target.read_bytes(), b"foreign")

    def test_prepare_cannot_insert_even_a_matching_video(self):
        with self.assertRaisesRegex(ValueError, "准备刮削"):
            self.slot.expose(self.sha, prepare=lambda: self.target.write_bytes(self.source.read_bytes()))
        self.assertEqual(self.source.stat().st_nlink, 1)
        self.assertFalse(self.source.samefile(self.target))

    def test_replace_target_during_validation_stops(self):
        record = self.slot.expose(self.sha)

        def change(*args):
            self.target.unlink()
            self.target.write_bytes(b"foreign")

        self.validate.side_effect = change
        with self.assertRaises(ValueError):
            self.slot.switch(record, self.output, self.digest, lambda: True)
        self.assertEqual(self.target.read_bytes(), b"foreign")
        self.assertEqual(playback.output_digest(self.source), self.sha)

    def test_session_before_and_during_copy(self):
        record = self.slot.expose(self.sha)
        self.assertIsNone(self.slot.switch(record, self.output, self.digest, lambda: False))
        self.validate.assert_not_called()
        self.assertIsNone(self.slot.switch(record, self.output, self.digest, iter([True, False]).__next__))
        self.assertTrue(self.source.samefile(self.target))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    @unittest.skipUnless(os.name == "posix", "Linux sticky directories")
    def test_scrape_window_restricts_group_and_closes_on_failure(self):
        self.target.parent.parent.chmod(0o750)
        self.source.chmod(0o640)
        record = self.slot.expose(self.sha)
        before = self.target.parent.stat().st_mode
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            with self.slot.allow_sidecars(record, 48199):
                self.assertEqual(self.target.parent.stat().st_mode & 0o7777, 0o3770)
                raise RuntimeError("timeout")
        self.assertEqual(self.target.parent.stat().st_mode, before)
        self.slot.check_original(record)
        for uid in (os.geteuid(), 0):
            with self.assertRaises(ValueError), self.slot.allow_sidecars(record, uid):
                self.fail("insecure scraper")
        self.source.chmod(0o660)
        with self.assertRaises(ValueError), self.slot.allow_sidecars(record, 48199):
            self.fail("writable original")

    @unittest.skipUnless(os.name == "posix", "Linux file ownership")
    def test_metadata_source_and_number_remain_bound(self):
        record = self.slot.expose(self.sha)
        nfo = self.target.with_suffix(".nfo")
        nfo.write_text("<movie><num>play</num><title>play Demo</title></movie>")
        for name in ("poster", "thumb", "fanart"):
            self.target.with_name(name + ".jpg").write_bytes(b"\xff\xd8\xffJPEG")
        with self.assertRaises(ValueError):
            playback.metadata_receipt(self.target, os.geteuid() + 1)
        record["metadata"] = playback.metadata_receipt(self.target, os.geteuid())
        self.slot.check_original(record)
        nfo.write_text("<movie><num>wrong</num><title>play Demo</title></movie>")
        with self.assertRaises(ValueError):
            self.slot.switch(record, self.output, self.digest, lambda: True)
        self.assertTrue(self.target.samefile(self.source))

    @unittest.skipUnless(os.name == "posix", "Linux dir_fd publication")
    def test_caption_publish_rollback_and_conflict(self):
        record = self.slot.expose(self.sha)
        srt = self.output.with_suffix(".zh-CN.srt")
        dest = self.target.with_suffix(".zh-CN.srt")
        srt.write_bytes(b"new caption")
        kwargs = {"subtitle_digest": playback.output_digest(srt)}
        change = self.slot.switch(record, self.output, self.digest, lambda: True, **kwargs)
        self.assertEqual(dest.read_bytes(), srt.read_bytes())
        self.slot.settle(record, change, rollback=True)
        self.assertFalse(dest.exists())
        self.slot.check_original(record)
        dest.write_bytes(b"unmanaged")
        with self.assertRaises(ValueError):
            self.slot.switch(record, self.output, self.digest, lambda: True, **kwargs)
        self.assertEqual(dest.read_bytes(), b"unmanaged")
        self.slot.check_original(record)

    def test_invalid_digest_bad_video_and_extra_link(self):
        record = self.slot.expose(self.sha)
        with self.assertRaises(ValueError):
            self.slot.switch(record, self.output, "0" * 64, lambda: True)
        self.validate.side_effect = ValueError("corrupt")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.slot.switch(record, self.output, self.digest, lambda: True)
        os.link(self.source, self.source.with_suffix(".other"))
        with self.assertRaisesRegex(ValueError, "链接数"):
            self.slot.switch(record, self.output, self.digest, lambda: True)
        self.assertEqual(playback.output_digest(self.target), self.sha)

    @unittest.skipUnless(os.name == "posix", "Linux dir_fd publication")
    def test_open_handle_rollback_then_success(self):
        record = self.slot.expose(self.sha)
        with self.target.open("rb") as reader:
            change = self.slot.switch(record, self.output, self.digest, lambda: True)
            self.assertEqual(reader.read(), b"original")
            self.assertEqual(self.target.read_bytes(), b"verified AV1")
        self.slot.settle(record, change, rollback=True)
        self.assertTrue(self.target.samefile(self.source))
        change = self.slot.switch(record, self.output, self.digest, lambda: True)
        self.slot.settle(record, change)
        self.assertEqual(self.source.stat().st_nlink, 1)
        self.assertEqual(playback.output_digest(self.source), self.sha)
        self.assertEqual(playback.output_digest(self.target), self.digest)
        with self.assertRaises(ValueError):
            self.slot.switch(record, self.output, self.digest, lambda: True)

    @unittest.skipUnless(os.name == "posix", "Linux dir_fd publication")
    def test_fuse_hidden_is_waited_for_and_never_unlinked(self):
        record = self.slot.expose(self.sha)
        change = self.slot.switch(record, self.output, self.digest, lambda: True)
        foreign = self.target.with_name("foreign.mp4")
        os.link(self.source, foreign)
        with self.assertRaises(ValueError):
            self.slot.settle(record, change, rollback=True)
        hidden = self.target.with_name(".fuse_hidden01234567abcdef01")
        foreign.rename(hidden)
        self.assertFalse(self.slot.settle(record, change, rollback=True))
        self.assertFalse(self.slot.settle(record, change))
        self.assertTrue(self.source.samefile(hidden))
        self.assertTrue(self.source.samefile(self.target.with_name(change["backup"])))
        self.assertEqual(self.target.read_bytes(), b"verified AV1")
        hidden.unlink()
        self.assertTrue(self.slot.settle(record, change, rollback=True))
        self.slot.check_original(record)

    @unittest.skipUnless(os.name == "posix", "Linux dir_fd publication")
    def test_rename_error_and_rollback_conflict(self):
        record = self.slot.expose(self.sha)
        with patch.object(os, "replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            self.slot.switch(record, self.output, self.digest, lambda: True)
        self.slot.check_original(record)
        change = self.slot.switch(record, self.output, self.digest, lambda: True)
        self.target.unlink()
        self.target.write_bytes(b"other")
        with self.assertRaises(ValueError):
            self.slot.settle(record, change, rollback=True)
        self.assertEqual(self.target.read_bytes(), b"other")


class JellyfinTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.source = {"Path": "/new.mp4", "Size": 8, "MediaStreams": [{"Type": "Video", "Codec": "h264"}]}
        self.item = {"Id": "movie", "Path": "/new.mp4", "MediaSources": [self.source],
                     "UserData": {"IsFavorite": True, "PlaybackPositionTicks": 1230000000, "Played": False}}
        self.sessions = []

        def respond(r):
            self.requests.append(r)
            if r.url.path == "/Sessions":
                return httpx.Response(200, json=self.sessions)
            return httpx.Response(200, json={"Items": [self.item], "TotalRecordCount": 1})

        client = self.enterContext(httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)))
        self.gate = JellyfinPlayback(client, "MMPLAY-12345678", "/new.mp4", "one")

    def test_no_second_source_no_id_change_no_full_refresh(self):
        self.assertEqual(self.gate.lookup()["position"], 1230000000)
        with self.assertRaises(ValueError):
            self.gate.lookup("wrong")
        self.item["MediaSources"].append(self.source)
        with self.assertRaises(ValueError):
            self.gate.lookup("movie")
        self.gate.notify()
        self.gate.notify("movie")
        self.assertEqual([r.url.path for r in self.requests if r.method == "POST"],
                         ["/Library/Media/Updated", "/Items/movie/Refresh"])

    def test_acceptance_refuses_an_existing_favorite_or_position(self):
        with self.assertRaisesRegex(ValueError, "初始状态"):
            trial.set_new_progress(self.gate, {"item": "movie"})
        self.assertFalse(any(r.method == "POST" for r in self.requests))

    def test_discovery_never_refreshes_a_parent_or_prior_item(self):
        item = dict(id="new", codec="h264", size=8, title="file", poster=False)
        gate = Mock()
        gate.lookup.side_effect = [None, None, item, dict(item, title="from nfo", poster=True)]
        with patch.object(trial.time, "sleep"):
            result = trial.discover_original(gate, {"size": 8}, {"metadata": {"title": "from nfo"}})
        self.assertTrue(result["poster"])
        gate.notify.assert_not_called()
        self.assertEqual(gate.client.post.call_args.args, ("/Items/new/Refresh",))

    def test_paused_and_unavailable_sessions_block(self):
        self.sessions = [{"NowPlayingItem": {"Id": "different"}}]
        self.assertTrue(self.gate.idle("movie"))
        self.sessions.append({"NowPlayingItem": {"Id": "movie"}, "PlayState": {"IsPaused": True}})
        self.assertFalse(self.gate.idle("movie"))
        self.sessions = {}
        with self.assertRaises(ValueError):
            self.gate.idle("movie")

    def test_publish_only_settles_after_same_id_and_probe(self):
        post = Mock()
        record = {"item": "movie", "identity": {"size": 8}}
        change = {"product": {}, "digest": "sha"}

        def notify(item):
            self.assertEqual(item, "movie")
            self.source.update(Size=6, MediaStreams=[{"Type": "Video", "Codec": "av1"}])

        with patch.object(JellyfinPlayback, "notify", side_effect=notify), patch.object(trial, "send"), \
                patch.object(trial, "receive", side_effect=[{"action": "idle"}, change]), \
                patch.object(trial, "request", return_value=True) as request:
            self.assertTrue(trial.publish(post, "t", self.gate, record, "sha", 6, Mock()))
        request.assert_called_once_with("settle", record=record, change=change, rollback=False)
        self.assertTrue(post.add_event.call_args.args[-1]["preserved"])
        self.assertFalse(any("UserData" in r.url.path for r in self.requests))

    def test_timeout_rolls_back_only_when_idle(self):
        record = {"item": "movie", "identity": {"size": 8}}
        for busy in [True, False]:
            self.sessions = [{"NowPlayingItem": {"Id": "movie"}}] if busy else []
            with patch.object(trial, "send"), patch.object(trial, "receive", return_value={"backup": "a"}), \
                    patch.object(trial, "request", return_value=True) as request:
                with self.assertRaises(ValueError if busy else RuntimeError):
                    trial.publish(Mock(), "t", self.gate, record, "sha", 6, Mock(), timeout=0)
                if busy:
                    request.assert_not_called()
                else:
                    self.assertTrue(request.call_args.kwargs["rollback"])

    def test_rollback_rechecks_sessions_while_waiting_for_reader(self):
        record = {"item": "movie", "identity": {"size": 8}}
        with patch.object(trial, "send"), patch.object(trial, "receive", return_value={"backup": "a"}), \
                patch.object(trial, "request", return_value=False) as request, \
                patch.object(trial.time, "sleep"), patch.object(JellyfinPlayback, "idle", side_effect=[True, False]):
            with self.assertRaisesRegex(ValueError, "播放中"):
                trial.publish(Mock(), "t", self.gate, record, "sha", 6, Mock(), timeout=0)
            request.assert_called_once()

    def test_empty_library_registration_blocks_start(self):
        client = Mock()
        listing = client.get.return_value.raise_for_status.return_value
        path = Path("/media/moviemuse/library")
        listing.json.return_value = {"Items": []}
        with self.assertRaisesRegex(ValueError, "物理目录"):
            trial.require_library_root(client, "id", path)
        listing.json.return_value = {"Items": [{"Type": "Folder", "Path": str(path)}]}
        trial.require_library_root(client, "id", path)
        client.post.assert_not_called()
        client.delete.assert_not_called()


class PrivateTrialTests(unittest.TestCase):
    def test_pieces_must_match_and_discovery_must_be_off(self):
        qb = Mock()
        direct = dict(url="http://127.0.0.1:1/announce", status=4)
        with tempfile.TemporaryDirectory() as root:
            staged = Path(root) / "new.mp4"
            staged.write_bytes(b"sample")
            piece = hashlib.sha1(b"sample").hexdigest()
            response = qb.get.return_value.raise_for_status.return_value
            response.json.side_effect = [[piece], [2], [direct, dict(url="** [DHT] **", status=0)]]
            self.assertEqual(trial.verify_pieces(qb, "hash", staged), 1)
            for invalid in ([["other"]], [[piece], [0]], [[piece], [2], [direct, dict(url="** [DHT] **", status=2)]],
                            [[piece], [2], [direct, dict(url="https://example.invalid/", status=1)]]):
                response.json.side_effect = invalid
                with self.assertRaises(ValueError):
                    trial.verify_pieces(qb, "hash", staged)
        qb.post.assert_not_called()

    def test_caption_proof_requires_consistent_srt_and_vtt(self):
        with tempfile.TemporaryDirectory() as root:
            product = Path(root).resolve() / "new.mp4"
            srt = product.with_suffix(".zh-CN.srt")
            vtt = product.with_suffix(".zh-CN.vtt")
            srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n小船\n", encoding="utf-8")
            vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n小船\n", encoding="utf-8")
            post = Mock()
            post.active_version.return_value = dict(has_chinese_subtitle=True, metadata={
                "subtitle_validation": dict(ok=True, path=str(srt), cue_count=1, video_duration=10.0)})
            self.assertEqual(trial.approved_subtitle(post, "new", product), playback.output_digest(srt))
            vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n小船\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "时间轴不一致"):
                trial.approved_subtitle(post, "new", product)

    def test_new_category_does_not_adopt_custom_downloads(self):
        qb = Mock()
        source = Path("/media/moviemuse/downloads/MMPLAY-12345678/test.mp4")
        response = qb.get.return_value.raise_for_status.return_value
        response.json.return_value = {trial.CATEGORY: {"savePath": str(source.parent.parent)}}
        trial.check_category(qb, source, trial.CATEGORY)
        for category in ("old", trial.CATEGORY):
            response.json.return_value = {category: {"savePath": "/media/study3"}}
            with self.assertRaises(ValueError):
                trial.check_category(qb, source, category)
        qb.post.assert_not_called()

    def test_reject_old_torrent_without_post(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "MMPLAY-12345678.mp4"
            path.write_bytes(b"demo")
            torrent = trial.private_torrent(path)
        self.assertIn(b"7:privatei1e", torrent)
        self.assertIn(b"http://127.0.0.1:1/announce", torrent)
        qb = Mock()
        qb.get.return_value.raise_for_status.return_value.json.side_effect = [
            dict(add_trackers_enabled=False, add_trackers_from_url_enabled=False, autorun_enabled=False,
                 autorun_on_torrent_added_enabled=False, temp_path_enabled=False), [{"hash": "old"}]]
        with self.assertRaisesRegex(ValueError, "接管"):
            trial.add_sample(qb, path.stem, path, {"torrent": base64.b64encode(torrent)})
        qb.post.assert_not_called()

    def test_wrong_seed_or_path_refused(self):
        name = "MMPLAY-12345678"
        source = Path("downloads") / name / "movie.mp4"
        row = dict(hash="abc", tags=name, name=source.name, private=True, auto_tmm=False,
                   content_path=str(source), save_path=str(source.parent), progress=1, amount_left=0,
                   size=9, completed=9, state="queuedUP")
        trial.verify_seed(row, name, "abc", source, 9)
        for k, v in dict(hash="old", tags="other", progress=0, private=False, auto_tmm=True,
                         content_path="other.mp4", save_path="other", state="error").items():
            with self.subTest(k=k), self.assertRaises(ValueError):
                trial.verify_seed(dict(row, **{k: v}), name, "abc", source, 9)

    def test_offline_then_only_matching_worker_dispatches(self):
        from devtools.unraid_link import WORKER
        services, peer, dispatch = Mock(), Mock(), Mock()
        peer.backend_url.return_value = WORKER
        record = {"hash": "abc", "sha256": "sha"}
        staged = Path("movie.mp4")
        with tempfile.TemporaryDirectory() as root, patch.object(trial.time, "sleep"), \
                patch("app.shared.transcode_output.output_digest", return_value="sha"):
            for worker in ("unpaired", "paired"):
                peer.status.side_effect = [{"online": False}, {"online": True, "worker_id": worker}]
                row = dict(status="waiting_worker", data={"instant_play": record},
                           torrent_hash="abc", input_path=str(staged), error_code="")
                services.postprocess().get_task.side_effect = [row, row, {"status": "completed"}]
                dispatch.return_value = {"status": "sent_to_worker"}
                args = (services, peer, dispatch, "paired", "t", record, staged, Path(root) / "out" / "v", Mock())
                if worker == "unpaired":
                    with self.assertRaises(ValueError):
                        trial.dispatch_one(*args)
                    dispatch.assert_not_called()
                else:
                    trial.dispatch_one(*args)
                    dispatch.assert_called_once_with("t")
