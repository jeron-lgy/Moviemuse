"""All deletion tests use synthetic bytes under TemporaryDirectory and in-process HTTP transports."""
import json
import os
import time
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.controller.media_clients import MediaClients
from app.controller.media_library import MediaLibrary
from app.controller.media_recycle import RETENTION
from app.controller.postprocessing import standard
from app.controller.scan import current_files, playback_dirs, selected_scan_dirs, exclusions
from app.controller.scanner import scan_libraries
from app.controller.subscription_service import SubscriptionService
from app.controller.subscriptions import resident, trial
from app.controller.torrents import torrent_info_hash

AV = "TEST-101"
ITEM = "a" * 32
RAW = b"d4:infod6:lengthi6e4:name12:TEST-101.mp4ee"
HASH = torrent_info_hash(RAW)


class LibraryFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "media"
        self.data = self.root.parent / "data"
        self.trash = self.root / "moviemuse/trash"
        self.trash.mkdir(parents=True)
        self.enterContext(patch.object(standard, "ROOT", self.root / "moviemuse"))
        self.enterContext(patch("app.controller.media_library.settings", return_value=([self.root], self.trash, self.data)))
        self.enterContext(patch("app.controller.media_library.scan_cache")).snapshot.return_value.result = None
        self.enterContext(patch.object(trial, "downloader", side_effect=lambda settings:settings))
        self.job = dict(av=AV, hash=HASH, phase="done", run="mmstd-" + "a"*16, source=AV+".mp4")
        self.enterContext(patch.object(resident, "jobs", return_value=[self.job]))
        slot, self.work = standard.paths(self.job)
        self.source, self.target = slot.source, slot.target
        self.side = self.target.with_suffix(".zh-CN.srt")
        self.other = self.target.with_name("OTHER-009.nfo")
        for p in (self.source, self.target, self.work, self.side, self.other):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"source" if p == self.source else b"done")

        def identity(p):
            return dict(size=p.stat().st_size, mtime_ns=p.stat().st_mtime_ns)
        self.job.update(product_size=4, change=dict(product=identity(self.target)),
            record=dict(hash=HASH, item=ITEM, source=str(self.source), path=str(self.target), identity=identity(self.source)))
        self.subs = SubscriptionService(self.data)
        self.row = self.subs.subscribe_av(dict(id=AV, jellyfin_path=str(self.target), jellyfin_item_id=ITEM,
                                           qb_hash=HASH, download_status="completed"))
        self.subs.update_av_download(AV,dict(qb_hash=HASH))
        self.tasks = []
        services = SimpleNamespace(subscriptions=lambda:self.subs, system_settings=lambda:SimpleNamespace(get=dict),
            postprocess=lambda:SimpleNamespace(list_tasks=lambda **kw:self.tasks))
        self.seed = dict(hash=HASH, progress=1, amount_left=0, state="stalledUP", save_path=str(self.source.parent),
                         content_path=str(self.source))
        self.seeds = [self.seed]
        self.logged = []
        self.playing = self.multi = self.absent = False
        self.library = MediaLibrary(services, self.connect)
        self.key = self.library.listing()["items"][0]["key"]
        self.assertTrue(HASH)

    def connect(self, config):
        http = httpx.Client(base_url="http://fake", transport=httpx.MockTransport(self.request))
        with patch("app.controller.media_clients.httpx.Client", return_value=http):
            client = MediaClients(dict(jellyfin=dict(url="http://fake", username="fake", api_key="test"),
                                       qbittorrent=dict(url="http://fake", api_key="test")))
        return client

    def request(self, req):
        path = req.url.path
        self.logged.append((req.method,path))
        if path == "/Users":
            return httpx.Response(200,json=[dict(Name="fake", Id="user")])
        if path.startswith("/Users/"):
            return httpx.Response(404 if self.absent else 200)
        if path == "/Library/VirtualFolders":
            return httpx.Response(200,json=[dict(ItemId=key, Locations=[str(self.root/"moviemuse/library")]) for key in "12"])
        if path == "/Items":
            items = [] if self.absent else [dict(Id=ITEM, Name=AV, Path=str(self.target))]
            return httpx.Response(200,json=dict(Items=items, TotalRecordCount=len(items)))
        if path == "/Sessions":
            return httpx.Response(200,json=[{"NowPlayingItem":{"Id":ITEM}}] if self.playing else [])
        if path == "/Library/Refresh":
            return httpx.Response(204)
        verb = path.split("/")[-1]
        if verb == "info":
            return httpx.Response(200,json=self.seeds)
        if verb == "files":
            return httpx.Response(200,json=[dict(name=self.source.name,size=6)]*(2 if self.multi else 1))
        if verb == "export":
            return httpx.Response(200,content=RAW)
        if verb == "stop":
            self.seed["state"] = "stoppedUP"
        elif verb == "delete":
            self.assertIn(b"deleteFiles=false", req.content)
            self.assertIn(HASH.encode(), req.content)
            self.seeds.clear()
        elif verb == "add":
            self.assertIn(b'name="stopped"\r\n\r\ntrue', req.content)
            self.assertIn(RAW,req.content)
            self.seeds.append(self.seed)
        else:
            self.fail(path)
        return httpx.Response(200)

    def preview(self, mode="all", block=True):
        return self.library.preview(dict(keys=[self.key,self.key], mode=mode, block=block))

    def apply(self, preview):
        return self.library.commit(dict(token=preview["token"], confirm=True))

    def manage(self, action, key, **extra):
        return self.library.manage(dict(action=action,key=key,confirm=True,**extra))


class LibraryTests(LibraryFixture):
    def test_scan_coalesces_hardlinks_and_excludes_staging(self):
        alias = self.root/"study3"/"sub"/self.target.name
        alias.parent.mkdir(parents=True)
        os.link(self.target, alias)
        roots = playback_dirs([self.root], self.trash)
        self.assertEqual(len(roots), 2)
        excluded = exclusions([self.root], self.trash)
        self.assertEqual(selected_scan_dirs([self.root], list(map(str,[alias.parent,self.trash,self.source.parent])),
                                            excluded), [alias.parent])
        scan = scan_libraries(roots+[alias.parent],excluded)
        self.assertEqual((len(scan.groups),scan.total_files,len(scan.files[0].linked_paths)), (0,1,1))
        alias.unlink()
        alias.write_bytes(b"other")
        self.assertEqual(len(scan_libraries(roots, excluded).groups),1)

    def test_flat_folder_index_does_not_rescan_for_every_video(self):
        root = self.root / "study3"
        root.mkdir()
        for i in range(100, 140):
            (root / f"TEST-{i}.mp4").write_bytes(b"sample")
            (root / f"TEST-{i}.zh-CN.srt").write_text("test")
        (root / "test-100-poster.JPG").write_bytes(b"poster")
        (root / "test-100.NFO").write_text("<movie><title>First</title></movie>")
        calls = []
        original = Path.iterdir
        def count(p):
            calls.append(p)
            return original(p)
        with patch.object(Path, "iterdir", count):
            result = scan_libraries([root])
        self.assertLessEqual(len(calls), 2)
        self.assertEqual(result.total_files, 40)
        self.assertTrue(all(len(f.subtitles) == 1 for f in result.files))
        self.assertEqual(result.files[0].title, "First")
        self.assertEqual(result.files[0].cover_path.name, "test-100-poster.JPG")

    def test_missing_cached_file_not_selectable(self):
        alias = self.root/"study3"/self.target.name
        alias.parent.mkdir()
        os.link(self.target, alias)
        cached = scan_libraries([self.target.parent, alias.parent])
        self.target.unlink()
        current = current_files(cached, [self.root], self.trash)
        self.assertEqual([f.path for f in current.files], [alias])
        alias.unlink()
        self.assertFalse(current_files(cached, [self.root], self.trash).files)
        self.assertFalse(self.library.listing(True)["items"])

    def test_cleanup_and_restore(self):
        self.assertEqual(len(self.library.listing()["items"]), 1)
        before = self.subs.get_subscribed_av()
        plan = self.preview()
        self.assertEqual([len(p["files"]) for p in plan["items"]], [4], plan)
        self.assertFalse(any(method=="POST" for method,_ in self.logged))
        with self.assertRaises(HTTPException):
            self.library.commit(dict(token=plan["token"]))
        result = self.apply(plan)
        self.assertFalse(result["skipped"], result)
        key, = result["done"]
        with self.assertRaises(HTTPException):
            self.apply(plan)
        self.assertFalse(self.source.exists() or self.target.exists() or self.side.exists() or self.work.exists())
        self.assertTrue(self.other.exists())
        self.assertFalse(self.seeds or self.subs.get_subscribed_av())
        self.assertTrue(self.subs.download_blocked("test101"))
        self.assertEqual(self.subs.subscribe_av(dict(id=AV)), {})
        with self.assertRaises(HTTPException):
            trial.eligible_state(AV,self.subs)
        self.target.write_bytes(b"replacement")
        with self.assertRaises(HTTPException):
            self.manage("restore", key)
        self.assertEqual(self.target.read_bytes(),b"replacement")
        self.target.unlink()
        self.manage("restore", key)
        self.assertEqual(self.target.read_bytes(),b"done")
        self.assertEqual(self.source.read_bytes(),b"source")
        self.assertTrue(self.work.exists() and self.side.exists() and self.seeds)
        self.assertFalse(self.subs.download_blocked(AV))
        self.assertEqual(self.subs.get_subscribed_av(),before)

    def test_playback_only_purge_requires_explicit_confirmation_and_age(self):
        key, = self.apply(self.preview("playback",False))["done"]
        self.assertTrue(self.seeds and self.source.exists() and self.work.exists())
        self.assertFalse(self.target.exists())
        with self.assertRaises(HTTPException):
            self.manage("purge",key)
        recycle = self.library.recycle()
        row = recycle.read(key)
        row["created"] -= RETENTION+1
        recycle.save(row,"recycled")
        with self.assertRaises(HTTPException):
            self.library.manage(dict(action="purge",key=key))
        self.manage("purge",key)
        self.assertFalse((recycle.bin/key).exists())
        self.assertTrue(self.other.exists())

    def test_source_only(self):
        self.assertTrue(self.apply(self.preview("source",False))["done"])
        self.assertTrue(self.target.exists() and self.side.exists())
        self.assertFalse(self.source.exists() or self.work.exists() or self.seeds)

    def test_rollback_if_move_fails(self):
        with patch("app.controller.media_recycle.os.link",side_effect=OSError):
            result = self.apply(self.preview())
        self.assertTrue(result["skipped"])
        self.assertTrue(self.seeds and self.target.exists() and self.source.exists())
        self.assertFalse(self.subs.download_blocked(AV))

    def test_pending_requires_both_and_rechecks(self):
        self.target.unlink()
        self.library.poll()
        self.assertFalse(self.library.listing(True)["items"])
        self.absent = True
        self.library.poll()
        self.assertTrue(self.library.listing()["items"][0]["pending"])
        self.assertFalse(any(m=="POST" for m,_ in self.logged))
        preview = self.preview()
        self.absent = False
        self.assertTrue(self.apply(preview)["skipped"])
        self.assertTrue(self.source.exists() and self.seeds)
        self.absent = True
        self.assertTrue(self.apply(self.preview())["done"])
        self.assertFalse(self.source.exists() or self.seeds)
        self.assertFalse(self.library.listing()["items"])

    def test_legacy_link_and_native_deletion(self):
        self.target.unlink()
        os.link(self.source, self.target)
        with patch.object(resident, "jobs", return_value=[]):
            self.library.listing(True)
            self.assertEqual(self.preview()["items"][0]["hash"], HASH)
            self.target.unlink()
            self.absent = True
            self.library.listing(True)
            result = self.apply(self.preview())
            self.assertTrue(result["done"])
            self.assertFalse(self.source.exists() or self.seeds)
            self.assertTrue(self.work.exists())

    def test_guard_conditions(self):
        self.playing = True
        self.assertTrue(self.preview()["skipped"])
        self.playing = False
        self.multi = True
        self.assertTrue(self.preview()["skipped"])
        self.multi = False
        self.tasks.append(dict(status="waiting_worker", input_path=str(self.source)))
        self.assertTrue(self.preview()["skipped"])
        self.tasks.clear()
        plan = self.preview()
        self.target.write_bytes(b"changed")
        self.assertTrue(self.apply(plan)["skipped"])
        self.assertTrue(self.source.exists() and self.seeds)

    def test_block_without_moving_files(self):
        self.manage("block",self.key)
        rule, = self.subs.download_exclusions().values()
        self.assertTrue(self.subs.download_blocked(AV))
        self.manage("unblock",rule["av"],origin=rule["origin"])
        self.assertFalse(self.subs.download_blocked(AV))
        self.assertTrue(self.target.exists())

    def enable(self):
        self.library.automatic(dict(enabled=True, confirm=True))
        result = self.library.listing(True)
        self.assertTrue(result["automatic"])
        self.assertEqual(result["coverage"]["armed"], 1, result)

    def later(self):
        with patch("app.controller.media_links.time.time", return_value=time.time()+320):
            self.library.poll()

    def test_inflight_long_number_is_display_only_and_requires_the_bound_playback(self):
        number = "MMPLAY-32801001"
        self.target = self.target.parent.parent / number / (number + ".mp4")
        self.target.parent.mkdir()
        self.target.write_bytes(b"sample")
        record = dict(path=str(self.target), item=ITEM)
        active = dict(av=number, phase="processing", record=record, run="mmstd-" + "d"*16)
        with patch.object(resident, "jobs", return_value=[active]):
            card, = self.library.listing(True)["items"]
            self.assertEqual(card["playback_av"], number)
            self.assertFalse(card["number"] or card["av"] or card.get("standard"))
            for change in ({"item": "b"*32}, {"path": str(self.source)}):
                with patch.dict(record, change):
                    self.assertNotIn("playback_av", self.library.listing(True)["items"][0])
            with patch.dict(active, av="OTHER-32801001"):
                self.assertNotIn("playback_av", self.library.listing(True)["items"][0])
        with patch.object(resident, "jobs", return_value=[active, dict(active)]):
            self.assertNotIn("playback_av", self.library.listing(True)["items"][0])

    def test_late_number_conflict_disarms_auto_and_rechecks_manual_cleanup(self):
        self.enable()
        self.assertIn("NFO", self.library.listing()["items"][0]["metadata"]["missing"])
        approved = self.preview()
        nfo = self.target.with_suffix(".nfo")
        nfo.write_text("<movie><num>OTHER-222</num></movie>")
        self.assertFalse(self.apply(approved)["done"])
        self.assertTrue(self.target.exists() and self.source.exists() and self.seeds)
        updated = self.library.listing(True)
        self.assertEqual(updated["coverage"]["armed"], 0)
        self.assertIn("OTHER-222", updated["items"][0]["metadata"]["conflict"])
        self.assertFalse(self.preview()["items"])
        nfo.unlink()
        self.target.unlink()
        self.absent = True
        self.library.poll()
        self.later()
        self.assertTrue(self.source.exists() and self.seeds)

    def test_updated_artwork_does_not_remove_recycle_protection_or_block_playback(self):
        self.enable()
        self.target.with_name("poster.jpg").write_bytes(b"\xff\xd8\xffnew")
        self.target.with_suffix(".nfo").write_text(f"<movie><num>{AV}</num><title>New</title></movie>")
        updated = self.library.listing(True)
        self.assertEqual(updated["coverage"]["armed"], 1)
        self.assertEqual(updated["items"][0]["metadata"]["missing"], ["缩略图", "背景图"])
        self.assertTrue(self.preview()["items"])
        self.assertTrue(self.target.exists() and self.source.exists() and self.seeds)

    def test_automatic_requires_confirmation_and_two_scheduled_checks(self):
        self.assertFalse(self.library.listing()["automatic"])
        with self.assertRaises(HTTPException):
            self.library.automatic(dict(enabled=True))
        with self.assertRaises(HTTPException):
            self.library.automatic(dict(enabled="yes",confirm=True))
        self.enable()
        self.target.unlink()
        self.absent = True
        self.library.poll()
        self.library.poll()
        with patch("app.controller.media_links.time.time", return_value=time.time()+310):
            self.assertTrue(self.library.listing(True)["items"][0]["pending"])
        self.assertFalse(any(method=="POST" for method,_ in self.logged))
        self.later()
        self.assertFalse(self.source.exists() or self.seeds)
        self.assertTrue(self.work.exists() and self.side.exists())
        self.assertTrue(self.subs.get_subscribed_av())
        row, = self.library.listing()["trash"]
        self.assertTrue(row["automatic"])
        self.assertEqual(len(row["files"]),1)
        self.later()
        self.assertEqual(self.logged.count(("POST","/api/v2/torrents/delete")),1)
        self.manage("restore",row["key"])
        self.assertTrue(self.source.exists() and self.seeds)
        self.later()
        self.assertTrue(self.source.exists() and self.seeds)

    def test_disabled_and_preexisting_deletions_are_not_replayed(self):
        self.target.unlink()
        self.absent = True
        self.library.automatic(dict(enabled=True,confirm=True))
        self.library.poll()
        self.later()
        self.assertTrue(self.library.listing()["items"][0]["pending"])
        self.assertTrue(self.seeds and self.source.exists())
        self.manage("dismiss",self.key)
        self.later()
        self.assertFalse(self.library.listing()["items"])

    def test_disabled_during_wait(self):
        self.enable()
        self.target.unlink()
        self.absent = True
        self.library.poll()
        self.library.automatic(dict(enabled=False, confirm=True))
        self.library.automatic(dict(enabled=True, confirm=True))
        self.later()
        self.assertTrue(self.seeds and self.source.exists())

    def test_ambiguous_seed_stays_manual_after_failed_attempt(self):
        self.enable()
        self.target.unlink()
        self.absent = self.multi = True
        self.library.poll()
        self.later()
        row, = self.library.listing()["items"]
        self.assertIn("手动",row["reason"])
        self.multi = False
        self.later()
        self.assertTrue(self.source.exists() and self.seeds)

    def test_replaced_source_or_active_task_never_detached(self):
        self.enable()
        self.target.unlink()
        self.absent = True
        self.library.poll()
        self.tasks.append(dict(status="waiting_worker",input_path=str(self.source)))
        self.later()
        self.tasks.clear()
        self.source.write_bytes(b"change")
        os.utime(self.source, (1,1))
        self.assertTrue(self.preview()["skipped"])
        self.assertTrue(self.source.exists() and self.seeds)

    def test_backfill_completed_history_without_subscription(self):
        self.subs.unsubscribe_av(AV)
        self.tasks.append(dict(av_id=AV,status="completed",torrent_hash=HASH,
                               input_path=str(self.source),output_path=str(self.target)))
        with patch.object(resident, "jobs", return_value=[]):
            self.enable()
            card, = self.library.listing()["items"]
            self.assertEqual(card["binding"],"已完成转码")
            self.target.unlink()
            self.absent = True
            self.library.poll()
            self.later()
            self.assertFalse(self.seeds or self.source.exists())

    def test_legacy_hardlink_without_subscription_and_conflict(self):
        self.subs.unsubscribe_av(AV)
        self.target.unlink()
        os.link(self.source,self.target)
        with patch.object(resident, "jobs", return_value=[]):
            self.enable()
            card, = self.library.listing()["items"]
            self.assertEqual(card["binding"],"硬链接")
            self.tasks.append(dict(av_id=AV,status="completed",torrent_hash="e"*40,
                                   input_path=str(self.source),output_path=str(self.target)))
            self.assertEqual(self.library.listing(True)["coverage"]["armed"],0)
            self.target.unlink()
            self.absent=True
            self.library.poll()
            self.later()
            self.assertTrue(self.preview()["skipped"])
            self.assertTrue(self.source.exists() and self.seeds)

    def test_unknown_media_needs_manual_review(self):
        self.subs.unsubscribe_av(AV)
        with patch.object(resident,"jobs",return_value=[]):
            self.library.automatic(dict(enabled=True,confirm=True))
            self.assertEqual(self.library.listing(True)["coverage"]["linked"],0)
            self.target.unlink()
            self.absent = True
            self.library.poll()
            self.later()
            self.assertTrue(self.library.listing()["items"][0]["pending"])
            self.assertTrue(self.preview()["skipped"])
            self.assertTrue(self.source.exists() and self.seeds)

    def test_subscription_only_is_a_manual_candidate(self):
        with patch.object(resident, "jobs", return_value=[]):
            self.library.automatic(dict(enabled=True,confirm=True))
            self.assertEqual(self.library.listing(True)["coverage"]["armed"],0)
            self.target.unlink()
            self.absent = True
            self.library.poll()
            self.later()
            self.assertTrue(self.source.exists() and self.seeds)
            self.assertTrue(self.preview()["items"])

    def test_historical_task_without_seed_is_visible_but_not_authority(self):
        self.subs.unsubscribe_av(AV)
        self.tasks.append(dict(av_id=AV,status="completed",torrent_hash=HASH,
                               input_path=str(self.source),output_path=str(self.target)))
        self.seeds.clear()
        with patch.object(resident, "jobs", return_value=[]):
            self.library.automatic(dict(enabled=True,confirm=True))
            data = self.library.listing(True)
            self.assertEqual(data["coverage"],dict(observed=1,history=1,linked=0,armed=0))
            self.assertEqual(data["items"][0]["history"],str(self.source))
            self.assertFalse(data["items"][0]["original"])

    def duplicates(self):
        folder = self.root / "study3"
        folder.mkdir(exist_ok=True)
        self.original = folder / "ABF-123.mp4"
        self.extra = folder / "ABF-123-4K.mp4"
        for path in (self.original, self.extra):
            path.write_bytes(b"synthetic")
        from app.controller import media_library
        media_library.scan_cache.snapshot.return_value.result = scan_libraries([folder])
        rows = [c for c in self.library.listing(True)["items"] if c["work"] and c["versions"] == 2]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({c["work"] for c in rows}),1)
        self.work_key = rows[0]["work"]
        self.versions = {self.work_key:rows[0]["version"]}
        self.extra_key = next(r["key"] for r in rows if r["path"] == str(self.extra))
        self.request_payload = dict(keys=[self.extra_key], mode="duplicates", versions=self.versions)
        return rows

    def test_smart_advice_rechecks_subtitles_before_preview_and_commit(self):
        rows = self.duplicates()
        for r in rows:
            r.update(sha256="test-equal", kinds=["exact"], subtitle="外挂字幕")
        self.library.groups[self.work_key]["kinds"] = ["exact"]
        for path in (self.original, self.extra):
            path.with_suffix(".srt").write_bytes(b"matching")
        def advice():
            return self.library.suggest({"versions": self.versions})["plans"][self.work_key]
        chosen = advice()
        self.assertEqual(chosen["best"], self.extra_key)
        self.assertEqual(len(chosen["drop"]), 1)
        request = dict(self.request_payload, keys=chosen["drop"], suggested=[self.work_key])
        preview = self.library.preview(request)
        self.assertEqual(len(preview["items"]), 1)
        self.assertEqual(preview["items"][0]["subtitles"][0]["action"], "reuse")
        self.extra.with_suffix(".srt").write_bytes(b"different")
        self.assertEqual(advice()["drop"], chosen["drop"])
        self.assertFalse(self.apply(preview)["done"])
        self.assertTrue(self.original.exists() and self.extra.exists())
        self.assertFalse(list(self.library.recycle().entries()))
        preview = self.library.preview(request)
        op, = preview["items"][0]["subtitles"]
        dest = Path(op["target"])
        self.assertNotEqual(dest, self.extra.with_suffix(".srt"))
        self.assertFalse(dest.exists())
        key, = self.apply(preview)["done"]
        self.assertEqual(dest.read_bytes(), b"matching")
        self.assertEqual(self.extra.with_suffix(".srt").read_bytes(), b"different")
        self.manage("restore", key)
        self.assertFalse(dest.exists())
        self.assertEqual(self.original.with_suffix(".srt").read_bytes(), b"matching")

    def test_subtitle_migration_never_overwrites_and_restore_keeps_user_edits(self):
        rows = self.duplicates()
        for r in rows:
            r["ticks"] = 60_000_000
        source = self.extra.with_suffix(".zh-CN.srt")
        source.write_bytes(b"subtitles")
        first = self.library.preview(self.request_payload)
        op, = first["items"][0]["subtitles"]
        self.assertEqual(op["action"], "attach")
        dest = Path(op["target"])
        self.assertTrue(dest.name.endswith(".zh-CN.srt"))
        dest.write_bytes(b"existing")
        self.assertFalse(self.apply(first)["done"])
        self.assertEqual(dest.read_bytes(), b"existing")
        dest.unlink()
        plan = self.library.preview(self.request_payload)
        key, = self.apply(plan)["done"]
        self.assertFalse(source.exists())
        self.assertEqual(dest.read_bytes(), b"subtitles")
        dest.write_bytes(b"edited by user")
        self.manage("restore", key)
        self.assertEqual(dest.read_bytes(), b"edited by user")
        self.assertEqual(source.read_bytes(), b"subtitles")

    def test_unknown_or_different_runtime_archives_and_purge_keeps_subtitles(self):
        rows = self.duplicates()
        sub = self.extra.with_suffix(".vtt")
        sub.write_bytes(b"captions")
        for runtimes in [(0,0), (60_000_000,90_000_000)]:
            for r,ticks in zip(rows,runtimes):
                r["ticks"] = ticks
            plan = self.library.preview(self.request_payload)
            op, = plan["items"][0]["subtitles"]
            self.assertEqual(op["action"], "archive")
        dest = Path(op["target"])
        self.assertIn(".moviemuse-subtitles", dest.parts)
        self.assertFalse(dest.parent.exists())
        key, = self.apply(plan)["done"]
        with patch("app.controller.media_recycle.time.time", return_value=time.time()+RETENTION+1):
            self.manage("purge", key)
        self.assertEqual(dest.read_bytes(), b"captions")

    def test_subtitle_rollback_and_changed_source_abort(self):
        self.duplicates()
        sub = self.extra.with_suffix(".srt")
        sub.write_bytes(b"first")
        plan = self.library.preview(self.request_payload)
        before = sub.stat()
        sub.write_bytes(b"other")
        os.utime(sub, ns=(before.st_atime_ns,before.st_mtime_ns))
        self.assertFalse(self.apply(plan)["done"])
        plan = self.library.preview(self.request_payload)
        dest = Path(plan["items"][0]["subtitles"][0]["target"])
        with patch("app.controller.media_recycle.move",side_effect=OSError("failed")):
            self.assertFalse(self.apply(plan)["done"])
        self.assertTrue(self.extra.exists())
        self.assertFalse(dest.exists())
        self.assertEqual(sub.read_bytes(), b"other")

    def test_unbound_download_only_spares_independent_duplicates(self):
        self.duplicates()
        self.tasks.append(dict(av_id="ABF-123", status="downloading"))
        self.library.listing(True)
        plan = self.library.preview(self.request_payload)
        self.assertEqual(len(plan["items"]),1)
        self.assertFalse(self.library.preview(dict(keys=[self.extra_key], mode="playback"))["items"])
        for key in ("input_path","output_path","supersede_path"):
            with patch.dict(self.tasks[0], {key:str(self.extra)}):
                self.assertFalse(self.library.preview(self.request_payload)["items"])
        self.tasks[0].update(status="transcoding")
        self.assertFalse(self.apply(plan)["done"])
        self.assertTrue(self.extra.exists())

    def playback_listing(self, paths):
        def catalog(client, roots):
            client.catalog_scope = "test"
            return [(dict(Id=c*32), dict(RunTimeTicks=500_000_000), str(p))
                    for c,p in zip("bcd",paths)]
        with patch.object(MediaClients, "catalog", catalog):
            return self.library.listing(True)["items"]

    def test_confirmed_seed_and_playback_allow_only_the_third_copy(self):
        from app.controller import media_library
        self.duplicates()
        third = self.original.with_name("ABF-123-720p.mp4")
        third.write_bytes(b"third")
        self.seeds.append(dict(self.seed,hash="a"*40,content_path=str(self.original)))
        self.tasks.append(dict(av_id="ABF-123",status="completed",input_path=str(self.original),
                               output_path=str(self.extra),torrent_hash="a"*40))
        media_library.scan_cache.snapshot.return_value.result = scan_libraries([third.parent])
        rows = self.playback_listing((self.original,self.extra,third))
        group = self.library.groups[self.work_key]
        versions = {self.work_key:group["version"]}
        key = next(r["key"] for r in rows if r["path"] == str(third))
        advice = self.library.suggest(dict(versions=versions))["plans"][self.work_key]
        self.assertEqual(advice["best"], self.extra_key)
        self.assertEqual(advice["drop"], [key])
        preview = self.library.preview(dict(mode="duplicates",versions=versions,keys=[key],suggested=[self.work_key]))
        self.assertEqual(len(preview["items"]),1)
        with patch.dict(self.seeds[-1], {"progress":0.5}):
            self.assertFalse(self.library.preview(dict(mode="duplicates",versions=versions,keys=[key]))["items"])
        self.seeds.pop()
        self.assertFalse(self.apply(preview)["done"])
        self.assertTrue(all(p.exists() for p in (third,self.original,self.extra)))

    def test_missing_old_hash_allows_playback_only_and_rechecks_original(self):
        self.duplicates()
        prior = self.original.with_name("retired.mp4")
        self.tasks.append(dict(av_id="ABF-123",status="completed",input_path=str(prior),
                               output_path=str(self.original),torrent_hash="b"*40))
        self.seeds.append(dict(self.seed,hash="a"*40,content_path=str(self.extra)))
        def refresh():
            rows = self.playback_listing((self.original,self.extra))
            return next(r for r in rows if r["path"] == str(self.original))
        row = refresh()
        self.assertEqual(row["playback_role"], "archived")
        self.assertFalse(row.get("original"))
        row["height"] = 1080
        req = dict(self.request_payload,keys=[row["key"]],suggested=[self.work_key])
        plan = self.library.preview(req)
        self.assertEqual(len(plan["items"]),1)
        prior.write_bytes(b"came back")
        self.assertFalse(self.apply(plan)["done"])
        self.assertTrue(refresh()["protected"])
        prior.unlink()
        self.seeds.append(dict(self.seed,hash="b"*40,content_path=str(prior)))
        self.assertTrue(refresh()["protected"])

    def test_smart_batch_rechecks_remaining_files_after_first_move(self):
        from app.controller import media_library
        from app.controller.scanner import scan_libraries
        self.duplicates()
        third = self.original.with_name("ABF-123-1080p.mp4")
        third.write_bytes(b"synthetic")
        media_library.scan_cache.snapshot.return_value.result = scan_libraries([third.parent])
        rows = [r for r in self.library.listing(True)["items"] if r["work"] == self.work_key]
        self.assertEqual(len(rows), 3)
        for r in rows:
            r["sha256"] = "equal"
        versions = {self.work_key: rows[0]["version"]}
        plan = self.library.suggest({"versions": versions})["plans"][self.work_key]
        self.assertEqual(len(plan["drop"]), 2)
        preview = self.library.preview(dict(mode="duplicates", keys=plan["drop"], versions=versions,
                                            suggested=[self.work_key]))
        result = self.apply(preview)
        self.assertEqual(result["skipped"], [])
        self.assertEqual(len(result["done"]), 2)
        self.assertTrue(self.extra.exists())

    def test_smart_preselects_lower_edition_and_rechecks_policy_at_commit(self):
        from app.controller.subscriptions import release_policy
        rows = self.duplicates()
        for r in rows:
            r.update(height=1080, source_profile=dict(
                edition="LTX" if r["key"] == self.extra_key else "普通",
                source_chinese=r["key"] != self.extra_key))
        def advice(**policy):
            with patch.object(release_policy, "load", return_value=dict(settings=release_policy.validate(policy))):
                return self.library.suggest({"versions": self.versions})["plans"][self.work_key]
        self.assertEqual(advice()["best"], self.extra_key)
        self.assertNotEqual(advice(preset="balanced")["best"], self.extra_key)
        self.assertNotEqual(advice(preset="custom", order=list(reversed(release_policy.TIERS)))["best"], self.extra_key)
        self.assertFalse(advice(protect=["ABF-123"])["best"])
        self.assertEqual(advice()["drop"], [r["key"] for r in rows if r["key"] != self.extra_key])
        request = dict(self.request_payload, keys=advice()["drop"], suggested=[self.work_key])
        plan = self.library.preview(request)
        self.assertEqual(plan["items"][0]["path"], str(self.original))
        self.assertFalse(plan["items"][0]["identical"])
        self.assertIn("优先级", plan["items"][0]["selection_reason"])
        self.assertTrue(self.original.exists())
        with patch.object(release_policy, "load", return_value=dict(settings=release_policy.validate(dict(preset="balanced")))):
            self.assertFalse(self.apply(plan)["done"])
        self.assertTrue(self.original.exists() and self.extra.exists())
        self.library.groups[self.work_key]["kinds"] = ["parts"]
        self.assertFalse(advice()["best"])
        with self.assertRaises(HTTPException):
            self.library.suggest({"versions": {self.work_key: "stale"}})

    def test_smart_only_exempts_queue_bound_to_the_retained_version(self):
        self.duplicates()
        self.tasks.append(dict(av_id="ABF-123",status="ready_to_run",input_path=str(self.extra)))
        rows = self.library.listing(True)["items"]
        row = next(r for r in rows if r["path"] == str(self.original))
        self.assertFalse(row["busy"])
        self.assertTrue(next(r for r in rows if r["key"] == self.extra_key)["busy"])
        self.assertTrue(self.library.suggest({"versions": self.versions})["plans"][self.work_key]["review"])
        row["height"] = 1080
        row["playProgress"] = True
        self.assertFalse(self.library.suggest({"versions": self.versions})["plans"][self.work_key]["drop"])
        next(r for r in rows if r["key"] == self.extra_key)["playProgress"] = True
        chosen = self.library.suggest({"versions": self.versions})["plans"][self.work_key]
        self.assertEqual(chosen["drop"], [row["key"]])
        self.assertIn("续播进度不会合并", chosen["priority"][row["key"]])
        request = dict(self.request_payload, keys=chosen["drop"], suggested=[self.work_key])
        self.assertTrue(self.library.preview(dict(keys=chosen["drop"], mode="playback"))["skipped"])
        preview = self.library.preview(request)
        self.assertEqual(len(preview["items"]), 1)
        for update in (dict(status="transcoding"),dict(output_path=str(self.original)),
                       dict(supersede_path=str(self.original)),dict(input_path="")):
            with patch.dict(self.tasks[0], update):
                self.assertFalse(self.library.preview(request)["items"])
        self.tasks[0]["input_path"] = str(self.original)
        self.assertFalse(self.apply(preview)["done"])
        self.assertTrue(self.original.exists() and self.extra.exists())

    def test_smart_tiebreak_and_protection(self):
        from app.controller.subscriptions import release_policy
        rows = self.duplicates()
        for r in rows:
            r.update(height=1080, size=12 if r["key"] == self.extra_key else 8, subtitle="外挂字幕")
        def plan(preset="smart"):
            with patch.object(release_policy, "load", return_value=dict(settings=release_policy.validate(dict(preset=preset)))):
                return self.library.suggest({"versions": self.versions})["plans"][self.work_key]
        self.assertEqual(plan()["best"], self.extra_key)
        self.assertIn("体积较小", next(iter(plan()["priority"].values())))
        self.assertEqual(plan("compact")["drop"], [self.extra_key])
        other = next(r for r in rows if r["key"] != self.extra_key)
        other.update(protected="做种路径")
        self.assertFalse(plan()["drop"])
        self.assertTrue(plan()["preserved"])
        self.assertFalse(plan()["review"])
        other.update(protected="", size=12)
        self.assertFalse(plan()["drop"])
        self.assertTrue(plan()["review"])

    def test_smart_handles_pending_and_guarded_files(self):
        rows = self.duplicates()
        def advice():
            return self.library.suggest({"versions": self.versions})["plans"][self.work_key]
        for r in rows:
            r.update(sha256="same", protected="做种路径")
        self.assertFalse(advice()["drop"])
        rows[0].update(pending=True)
        self.assertIn("保留原片", advice()["message"])
        self.assertTrue(advice()["review"])
        self.assertFalse(advice()["best"])

    def test_duplicate_guard_keeps_survivor_and_tracks_restore(self):
        rows = self.duplicates()
        bad = self.library.preview(dict(self.request_payload, keys=[r["key"] for r in rows]))
        self.assertEqual(len(bad["skipped"]), 2)
        self.assertFalse(bad["items"])
        plan = self.library.preview(self.request_payload)
        self.assertEqual([r["path"] for r in plan["items"]], [str(self.extra)])
        key, = self.apply(plan)["done"]
        self.assertTrue(self.original.exists())
        self.assertFalse(self.extra.exists())
        self.assertTrue(self.seeds)
        self.manage("restore",key)
        self.assertTrue(self.extra.exists())
        self.assertEqual([e["action"] for e in self.library.listing()["events"]],["restored","recycled"])

    def test_lost_survivor_aborts_duplicate_commit(self):
        self.duplicates()
        plan = self.library.preview(self.request_payload)
        self.original.unlink()
        self.assertTrue(self.apply(plan)["skipped"])
        self.assertTrue(self.extra.exists())

    def test_preserved_versions_require_confirmation_and_expire(self):
        self.duplicates()
        req = dict(keys=[self.work_key], action="remember", versions=self.versions)
        plan = self.library.preview(self.request_payload)
        with self.assertRaises(HTTPException):
            self.library.organize(req)
        self.library.organize(dict(req,confirm=True))
        self.assertTrue(self.library.listing()["remembered"][0]["valid"])
        self.assertTrue(self.apply(plan)["skipped"])
        self.assertTrue(self.library.preview(self.request_payload)["skipped"])
        self.extra.write_bytes(b"other version")
        self.assertFalse(self.library.listing(True)["remembered"][0]["valid"])
        self.assertTrue(self.library.preview(self.request_payload)["skipped"])
        self.library.organize(dict(req,action="forget",confirm=True))
        self.assertFalse(self.library.listing()["remembered"])

    def test_library_preference_and_block_are_persisted_without_moving_files(self):
        rows = self.duplicates()
        self.library.organize(dict(action="preference", value="verified", confirm=True))
        self.library.organize(dict(action="block",keys=[self.work_key,self.work_key],confirm=True))
        result = self.library.listing()
        self.assertEqual(result["preference"], "verified")
        self.assertEqual([r["av"] for r in result["blocks"]], ["ABF-123"])
        self.assertTrue(self.original.exists() and self.extra.exists())
        keys = [r["key"] for r in rows]
        self.assertEqual(len(self.library.subtitle_paths(dict(keys=keys+keys,confirm=True))),2)
        self.extra.unlink()
        with self.assertRaises(HTTPException):
            self.library.subtitle_paths(dict(keys=keys,confirm=True))
        self.assertFalse(any(method=="POST" for method,_ in self.logged))


    def test_returning_path_or_live_item_prevents_recycle(self):
        self.enable()
        self.target.unlink()
        self.absent = True
        self.library.poll()
        self.absent = False
        self.later()
        self.assertTrue(self.source.exists() and self.seeds)
        self.absent = True
        self.library.poll()
        self.target.write_bytes(b"back")
        self.later()
        self.assertTrue(self.source.exists() and self.seeds)

    def test_migration_of_old_missing_entry_is_manual(self):
        file = self.data / "library-links.json"
        file.unlink()
        (self.data / "library-observed.json").write_text(json.dumps({self.key:[ITEM,HASH]}))
        self.target.unlink()
        self.absent = True
        self.library.automatic(dict(enabled=True,confirm=True))
        self.library.poll()
        self.later()
        self.assertTrue(self.library.listing()["items"][0]["pending"])
        self.assertTrue(self.source.exists() and self.seeds)


if __name__ == "__main__":
    unittest.main()
