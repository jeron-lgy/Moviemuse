"""No live network, real databases and file handoff under TemporaryDirectory."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi import BackgroundTasks, HTTPException

from app.controller.subscriptions import trial
from app.controller.torrents import bencode, torrent_info_hash
from devtools.trial_transfer import transfer


class TrialTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(root / "data"),
            MEDIA_DIRS=str(root), TRASH_DIR=str(root / "trash"), MOVIEMUSE_INSTANCE_ID="unraid-dev",
            MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        import app.main as main
        self.main = main
        for key in ["subscription_service", "postprocess_service", "system_settings_service", "app_log_service"]:
            self.enterContext(patch.object(main, key, None))
        self.enterContext(patch.multiple(trial, ROOT=root, STATE=root / "state.json", SANDBOX=root / "work"))
        self.run_id = "mmdev-" + "a" * 16
        self.av = "ABC-123"
        self.download = root / "downloads"
        self.library = root / "library"
        self.library.mkdir()
        (trial.SANDBOX / "input").mkdir(parents=True)
        (self.download / self.run_id).mkdir(parents=True)
        (root / ".trial-online").touch()
        self.state = dict(phase="armed", excluded=["OLD-001"], run=self.run_id, worker="device",
                          library_id="lib", jellyfin_url="http://jf", excluded_hashes=[])
        trial.write_json(trial.STATE, self.state)
        trial.write_json(root / "downloader.json", dict(url=trial.QB, category="study3",
                         save_path="/media/study3", tags="moviemuse", api_key="fake"))
        self.services = main.controller_services
        self.sub = self.services.subscriptions()
        self.sub.update_settings({"poll_enabled": False})
        self.post = self.services.postprocess()
        self.post.update_settings(dict(download_dir="/sandbox/input", output_dir="/sandbox/output",
            auto_transcode_enabled=True, auto_subtitle_enabled=True, target_codec="av1",
            external_qb_adopt_enabled=False, worker_auto_run=False))
        self.services.system_settings().update({"jellyfin": dict(url="http://jf", api_key="test",
            dedupe_enabled=True, library_id="lib")})
        self.torrent = bencode({b"info": {b"name": b"ABC-123.mp4", b"length": 5}})
        self.digest = torrent_info_hash(self.torrent)
        self.path = "/media/study3/" + self.run_id
        self.item = dict(hash=self.digest, category="study3", save_path=self.path, progress=1,
            state="stoppedUP", tags="moviemuse", size=5, content_path=self.path + "/ABC-123.mp4")
        self.seen = []
        self.rows = []
        self.compute = Mock()
        self.compute.status.return_value = {"worker_id":"device", "online":True}
        self.dispatch = Mock()
        self.matches = self.enterContext(patch.object(trial, "find_jellyfin_matches", return_value=[]))
        self.enterContext(patch.object(main, "find_jellyfin_match", return_value=None))
        self.enterContext(patch.object(main, "search_mteam", return_value={"results":[
            {"id":"12", "title":"ABC-1234"}, {"id":"13", "title":"ABC-123 demo"}]}))
        self.fetch = self.enterContext(patch("app.controller.subscriptions.acquisition.download_mteam_torrent",
                                            return_value=(self.torrent,"fixture.torrent")))
        client = httpx.Client
        self.enterContext(patch.object(httpx, "Client", side_effect=lambda **kw: client(
            transport=httpx.MockTransport(self.respond), **kw)))

    def respond(self, request):
        path = request.url.path
        self.seen.append((request.method, path))
        if path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[{"Locations": ["/media/moviemuse/library"]}])
        if path == "/Items":
            return httpx.Response(200, json={"TotalRecordCount": getattr(self, "found", 0)})
        if path == "/api/v2/torrents/categories":
            return httpx.Response(200, json={"moviemuse-new": {"savePath": "/media/moviemuse/downloads"}})
        if path == "/api/v2/torrents/info":
            self.assertEqual(request.url.params["hashes"], self.digest)
            return httpx.Response(200, json=self.rows)
        if path == "/api/v2/torrents/add":
            body = request.read()
            if trial.standard_state():
                run = trial.standard_state()["run"]
                self.path = "/media/moviemuse/downloads/" + run
                self.assertNotIn(b'name="tags"', body)
                self.item.update(category="moviemuse-new", tags="", save_path=self.path,
                                 auto_tmm=False, content_path=self.path + "/ABC-123.mp4", state="stalledUP")
                self.assertIn(b"moviemuse-new", body)
            else:
                self.assertNotIn(b"moviemuse," + self.run_id.encode(), body)
            self.assertIn(self.path.encode(), body)
            self.assertIn(b'autoTMM"\r\n\r\nfalse', body)
            self.rows = [self.item]
            return httpx.Response(200, text=getattr(self, "add_response", "Ok."))
        if path == "/api/v2/torrents/files":
            return httpx.Response(200, json=[{"name":"ABC-123.mp4","size":5}])
        if path == "/Library/Media/Updated":
            self.assertEqual([item["Path"] for item in json.loads(request.content)["Updates"]],
                             ["/media/study_h265/ABC-123/ABC-123.mp4", "/media/study_h265/ABC-123"])
            return httpx.Response(204)
        self.fail(path)

    def submit(self):
        class Request:
            async def json(self):
                return dict(id="ABC-123", title="demo", actresses=[{"name":"Demo"}],single_trial=True)
        tasks = BackgroundTasks()
        asyncio.run(self.main.subscription_api.api_subscribe_av(Request(), tasks))
        asyncio.run(tasks())
        self.assertEqual(self.fetch.call_args.args[0], "13")

    def tick(self):
        trial.tick(self.services, self.main.torrent_client, self.dispatch, self.compute)
        return trial.read()["phase"]

    def move(self):
        plan = trial.transfer({})
        transfer(plan, trial.SANDBOX, self.download, self.library)
        trial.transfer(dict(plan, ok=True))

    def test_dialog_checks_library_without_reserving_or_creating_a_task(self):
        check = self.main.subscription_api.api_trial_preflight
        self.matches.return_value = [{"id": "already-here"}]
        self.assertTrue(check("abc-123")["in_library"])
        self.matches.return_value = []
        self.assertFalse(check("abc-123")["in_library"])
        self.matches.side_effect = RuntimeError("Jellyfin API 返回 HTTP 401")
        with self.assertRaises(HTTPException) as err:
            check("abc-123")
        self.assertEqual(err.exception.status_code, 502)
        with self.assertRaises(HTTPException) as err:
            check("OLD-001")
        self.assertEqual(err.exception.status_code, 409)
        self.assertEqual(trial.read(), self.state)
        self.assertFalse(self.sub.is_av_subscribed(self.av))
        self.assertFalse(self.post.list_tasks())
        self.assertFalse(self.seen)

    def test_inherited_and_concurrent_subscriptions_are_rejected(self):
        with self.assertRaises(HTTPException):
            trial.reserve("OLD-001", self.sub)
        trial.reserve("ABC-123", self.sub)
        with self.assertRaises(HTTPException):
            trial.reserve("ABC-456", self.sub)

    def prepare_standard(self):
        trial.update(self.state, "done")
        (trial.ROOT / "standard-online").touch()
        self.post.update_settings({"external_qb_trash_source_enabled": False})
        self.torrent = bencode({b"info": {b"name": b"ABC-123.mp4", b"length": 5, b"private": 1}})
        self.digest = torrent_info_hash(self.torrent)
        self.item["hash"] = self.digest
        self.fetch.return_value = (self.torrent, "fixture.torrent")

    def test_standard_new_single_private_download(self):
        self.prepare_standard()
        self.submit()
        current = trial.standard_state()
        self.assertEqual(current["phase"], "downloading")
        self.assertEqual(current["hash"], self.digest)
        with self.assertRaises(HTTPException):
            trial.reserve("ABC-456", self.sub, services=self.services)
        self.assertEqual(trial.read(), self.state)
        trial.validate_torrent(self.item, current)
        with self.assertRaises(ValueError):
            trial.validate_torrent(dict(self.item, tags="mmstd-" + "f"*16), current)
        for fn in (self.main.subscription_api.api_unsubscribe_av, self.main.subscription_api.api_download_subscription_av):
            with self.assertRaises(HTTPException) as err:
                fn(self.av)
            self.assertEqual(err.exception.status_code, 409)

    def test_preview_two_processes_preserve_other_rows_and_refresh_the_list(self):
        from app.controller.subscription_service import SubscriptionService
        self.sub.subscribe_av({"id": "OLD-001"})
        self.sub.subscribe_av({"id": self.av})
        def snapshot():
            with self.sub._connect() as conn:
                return tuple(conn.execute("SELECT data,updated_at FROM subscription_av WHERE id='OLD-001'").fetchone())
        old = snapshot()
        peer = SubscriptionService(self.sub.data_dir)
        self.sub.subscribe_av({"id": "NEW-002"})
        peer.update_av_download(self.av, {"download_status": "processing"})
        self.sub.update_settings({"poll_enabled": False})
        rows = {r["id"]: r for r in self.sub.get_subscribed_av()}
        self.assertEqual(set(rows), {"OLD-001", self.av, "NEW-002"})
        self.assertEqual(rows[self.av]["download_status"], "processing")
        self.assertEqual(old, snapshot())
        self.sub.update_av_download(self.av, {"download_status": "completed"})
        with self.assertRaises(RuntimeError):
            peer.update_av_download(self.av, {"download_status": "downloading"})
        self.assertEqual(next(r for r in peer.get_subscribed_av() if r["id"] == self.av)["download_status"], "completed")

    def test_standard_existing_must_be_explicit_and_unbound(self):
        self.prepare_standard()
        self.state["excluded"].append(self.av)
        trial.write_json(trial.STATE, self.state)
        self.sub.subscribe_av({"id": self.av, "title": "demo", "actresses": [{"name": "Demo"}]})
        api = self.main.subscription_api.api_standard_download
        with self.assertRaises(HTTPException):
            api(self.av, BackgroundTasks())
        trial.write_json(trial.ROOT / "eligible.json", [self.av])
        rows = self.sub.get_subscribed_av()
        self.assertEqual(trial.subscription_view(self.services, rows)["phase"], "armed")
        self.assertTrue(rows[0]["standard_available"])
        self.assertFalse(trial.existing_allowed(dict(rows[0], qb_hash="old"), self.state, {self.av}))
        tasks = BackgroundTasks()
        self.assertEqual(api(self.av, tasks)["status"], "queued")
        self.assertFalse(self.fetch.called)
        asyncio.run(tasks())
        self.assertEqual(trial.standard_state()["phase"], "downloading")
        self.assertEqual(len(self.sub.get_subscribed_av()), 1)
        self.assertEqual(self.seen.count(("POST", "/api/v2/torrents/add")), 1)

    def test_standard_global_jellyfin_duplicate_blocks_before_subscribing(self):
        self.prepare_standard()
        self.found = 1
        with self.assertRaises(HTTPException):
            self.submit()
        self.assertFalse(self.fetch.called)
        self.assertFalse(self.sub.is_av_subscribed(self.av))
        self.assertEqual(trial.available_state()["phase"], "armed")

    def test_standard_rejects_public_torrent_before_qb_add(self):
        self.prepare_standard()
        blob = bencode({b"info": {b"name": b"ABC-123.mp4", b"length": 5}})
        self.fetch.return_value = (blob, "public.torrent")
        self.digest = torrent_info_hash(blob)
        self.submit()
        self.assertNotIn(("POST", "/api/v2/torrents/add"), self.seen)
        self.assertEqual(trial.standard_state()["phase"], "skipped")
        self.assertIsNone(self.post.get_qb_torrent(self.digest))

    def test_duplicate_is_never_tagged_or_bound(self):
        self.rows = [self.item]
        self.submit()
        self.assertEqual(self.seen, [("GET", "/api/v2/torrents/info")])
        self.assertIsNone(self.post.get_qb_torrent(self.digest))
        self.assertEqual(trial.read()["phase"], "armed")
        self.assertEqual(self.main.poll_qb_postprocess_once()["checked"], 0)

    def test_ambiguous_add_requires_owned_download_without_reposting(self):
        self.add_response = ""
        self.submit()
        self.assertEqual(trial.read()["phase"], "downloading")
        self.assertEqual([m for m, _ in self.seen], ["GET", "POST", "GET"])

    def test_ambiguous_add_with_foreign_tags_stops_without_binding(self):
        self.add_response = "{}"
        self.item["tags"] = "moviemuse,mmdev-" + "d"*16
        self.submit()
        self.assertEqual(trial.read()["phase"], "held")
        self.assertIsNone(self.post.get_qb_torrent(self.digest))
        self.assertEqual([m for m, _ in self.seen], ["GET", "POST", "GET"])

    def test_wrong_directory_or_tags_cannot_be_taken_over(self):
        for key, value in [("save_path", "/media/study3"), ("tags","mmdev-" + "f"*16), ("hash","other"),
                           ("content_path",self.path + "/../old.mp4"), ("category","other")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                trial.validate_torrent(dict(self.item, **{key:value}),dict(self.state,hash=self.digest))

    def test_trial_card_tracks_worker_and_subtitle_without_reconciling_old_jobs(self):
        self.submit()
        state = trial.read()
        current = self.sub.get_subscribed_av()[0]
        stored = dict(current)
        unrelated = {"id": "OLD-001", "download_status": "waiting_worker"}
        trial.update(state, "processing", message="正在处理")
        for phase, data, expected in [
            ("transcoding", {"worker_sync": {"progress": {"progress": 0.123}}}, "正在转码 12.3%"),
            ("subtitle_processing", {"subtitle_status": {"status": "translating", "progress": .9}}, "正在翻译字幕 90.0%"),
        ]:
            self.post.update_task(state["task"], status=phase, data=data)
            rows = [dict(unrelated), dict(current)]
            info = trial.subscription_view(self.services, rows)
            self.assertEqual(info["message"], expected)
            self.assertEqual(rows[1]["download_message"], expected)
            self.assertEqual(rows[1]["download_status"], "processing")
            self.assertEqual(rows[0], unrelated)
        self.assertEqual(self.sub.get_subscribed_av()[0], stored)
        wrong = dict(stored, qb_hash="another")
        trial.subscription_view(self.services, [wrong])
        self.assertEqual(wrong["download_message"], stored["download_message"])

    def test_transfer_refuses_existing_folder_and_path_escape(self):
        item = dict(av=self.av, run=self.run_id, phase="publish",source="ABC-123.mp4",size=5)
        (self.library / self.av).mkdir()
        with self.assertRaises(FileExistsError):
            transfer(item,trial.SANDBOX,self.download,self.library)
        with self.assertRaises(ValueError):
            transfer(dict(item, source="../old.mp4"),trial.SANDBOX,self.download,self.library)

    def check_temporary_401(self, phase):
        self.matches.side_effect = RuntimeError("Jellyfin API 返回 HTTP 401")
        count = self.matches.call_count
        self.assertEqual(self.tick(), phase)
        self.assertIn("HTTP 401", trial.public()["message"])
        self.assertEqual(self.tick(), phase)
        self.assertEqual(self.matches.call_count, count + 1)
        self.matches.side_effect = None
        trial.update(trial.read(), phase, lookup_after=0)

    def test_retry_uses_original_copy_and_never_pushes_another_torrent(self):
        from dataclasses import replace
        self.submit()
        self.assertEqual(self.tick(), "stage")
        source = self.download / self.run_id / "ABC-123.mp4"
        source.write_bytes(b"video")
        self.move()
        self.assertEqual(self.tick(), "processing")
        task_id = trial.read()["task"]
        copy = trial.SANDBOX / "input" / self.run_id / source.name
        output = trial.SANDBOX / "output" / self.av / source.name
        self.post.update_task(task_id, status="failed", error_code="worker_failed", output_path=str(output),
                              data={"worker_id": "device", "source_identity": trial.file_identity(copy)})
        self.assertEqual(self.tick(), "held")
        api = replace(self.main.postprocess_api, compute=self.compute, api_run_postprocess_task=self.dispatch)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"keep")
        with self.assertRaises(HTTPException):
            api.api_retry_postprocess_task(task_id)
        self.assertEqual(output.read_bytes(), b"keep")
        output.unlink()
        self.assertEqual(api.api_retry_postprocess_task(task_id)["status"], "ready_to_run")
        self.assertEqual(self.tick(), "processing")
        self.dispatch.assert_called_once_with(task_id)
        self.assertEqual(self.seen.count(("POST", "/api/v2/torrents/add")), 1)
        self.assertEqual(source.read_bytes(), b"video")

    def test_one_manual_subscription_through_exact_jellyfin_confirmation(self):
        self.submit()
        self.assertEqual(trial.read()["phase"], "downloading")
        self.assertEqual(self.tick(), "stage")
        source = self.download / self.run_id / "ABC-123.mp4"
        source.write_bytes(b"video")
        self.move()
        self.assertEqual(self.tick(),"processing")
        task_id = trial.read()["task"]
        self.tick()
        self.dispatch.assert_called_once_with(task_id)
        output = trial.SANDBOX / "output" / self.av / source.name
        output.parent.mkdir(parents=True)
        output.write_bytes(b"product")
        for ext in (".zh-CN.srt", ".zh-CN.vtt"):
            output.with_suffix(ext).write_text("00:00:01 --> 00:00:02\n字幕", encoding="utf-8")
        self.post.add_version(av_id=self.av,path=str(output),codec="av1",status="active",
                              has_chinese_subtitle=True,source_type="subscription")
        self.post.update_task(task_id,status="completed",output_path=str(output),data={"worker_id":"device"})
        self.check_temporary_401("processing")
        self.assertFalse((self.library / self.av).exists())
        # Jellyfin may index the seeding input and an unrelated copy. Only the
        # exact input of this trial can be excluded from pre-publication checks.
        download = {"id": "input", "path": self.item["content_path"]}
        self.matches.return_value = [download, {"id": "other", "path": "/media/old/ABC-123.mp4"}]
        self.assertEqual(self.tick(), "held")
        self.assertFalse((self.library / self.av).exists())
        self.sub.update_av_download(self.av, dict(status="in_library", library_status="in_library",
                                    jellyfin_item_id="input", jellyfin_path=download["path"]))
        self.matches.return_value = [download]
        self.assertEqual(self.main.api_retry_postprocess_task(task_id)["status"], "rechecking")
        self.assertFalse(self.sub.get_subscribed_av()[0].get("jellyfin_item_id"))
        self.assertEqual(self.tick(),"publish")
        self.move()
        self.assertEqual(self.tick(),"indexing")
        self.check_temporary_401("indexing")
        self.matches.return_value = [download, {"id":"old","path":"/other/ABC-123.mp4"}]
        self.assertEqual(self.tick(),"indexing")
        self.assertNotIn("401", trial.public()["message"])
        self.matches.return_value = [{"id":"new","name":"demo","path":"/media/study_h265/ABC-123/ABC-123.mp4"}]
        self.assertEqual(self.tick(), "indexing")
        new = self.matches.return_value[0]
        streams = [{"Type": "Video", "Codec": "av1"}]
        new["sources"] = [{"Path": new["path"], "Size": output.stat().st_size, "MediaStreams": streams}]
        for ext in (".srt", ".vtt"):
            self.assertEqual(self.tick(), "indexing")
            streams.append({"Type": "Subtitle", "IsExternal": True,
                            "Path": "/media/study_h265/ABC-123/ABC-123.zh-CN" + ext})
        self.assertEqual(self.tick(),"done")
        self.assertEqual(self.sub.get_subscribed_av()[0]["jellyfin_item_id"],"new")
        self.assertEqual(self.seen.count(("POST","/api/v2/torrents/add")),1)
        self.assertEqual(self.seen.count(("POST","/Library/Media/Updated")),1)
        self.dispatch.assert_called_once_with(task_id)
        self.assertEqual(source.read_bytes(), b"video")
        self.assertEqual(len(list((self.library / self.av).iterdir())),3)
