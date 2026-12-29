"""Offline upgrade tests use a temporary database, two new seeds and one fake player."""
from contextlib import nullcontext
from pathlib import Path
import os
import tempfile
import time
import unittest
from unittest.mock import Mock,patch
import httpx

from app.controller.postprocessing import activation, instant_play, standard, upgrade_files
from app.controller.postprocessing.qbittorrent import TorrentClient
from app.controller.torrents import bencode, torrent_info_hash
from app.controller.postprocess_service import PostprocessService
from app.controller.playback_versions import PlaybackVersions
from app.controller.subscriptions import trial, resident, upgrade_runner, release_policy, upgrades, standard_runner
from app.controller.subscriptions.release import release_profile, archive_source
from app.controller.subscriptions import manual_wash, stages
from fastapi import HTTPException
from app.shared.transcode_output import file_identity, output_digest


@unittest.skipUnless(os.name=="posix", "POSIX production mount behavior")
class _Baseline(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(trial,"ROOT",root/"state"))
        self.enterContext(patch.object(standard,"ROOT",root/"media"))
        self.enterContext(patch.dict(os.environ,MOVIEMUSE_INSTANCE_ID="unraid-dev",MOVIEMUSE_STANDARD="1",
                                     MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        resident.set_auto(True)
        release_policy.save(dict(settings={"automatic":True},revision="",confirm_future=True))
        self.post=PostprocessService(root/"config")
        post=self.post
        self.av="DEMO-123"
        self.parent=parent=dict(resident=True,standard=True,phase="done",created=1,av=self.av,run="mmdev-"+"1"*16,
            worker="worker",watch_id=release_policy.load()["cohort"],hash="a"*40,source="DEMO-123.mp4",size=8)
        self.slot,_=standard.paths(parent)
        t=self.slot.target
        t.parent.mkdir(parents=True,mode=0o750)
        self.slot.source.parent.mkdir(parents=True)
        self.slot.source.write_bytes(b"ORIGINAL")
        t.write_bytes(b"old_av1")
        sub=t.with_suffix(".zh-CN.srt")
        sub.write_bytes(b"old_sub")
        (t.parent/".moviemuse-owner").write_text("a"*32)
        t.with_suffix(".nfo").write_text("<movie><title>DEMO-123 Test</title><num>DEMO-123</num></movie>")
        for pic in ("poster","thumb","fanart"):
            t.with_name(pic+".jpg").write_bytes(b"\xff\xd8\xffgood")
        rec=dict(owner="a"*32,item="jfID",folder=t.parent.stat().st_ino,path=str(t),source=str(self.slot.source),
                 run=parent["run"],hash=parent["hash"],original_codec="hevc",original_width=1920,original_height=1080,
                 sha256=output_digest(self.slot.source),identity=file_identity(self.slot.source),
                 metadata=instant_play.metadata_receipt(t,os.geteuid(),native=True))
        old_task=post.create_task(av_id=self.av,task_type="subscription")
        post.bind_qb_torrent(task_id=old_task["id"],av_id=self.av,torrent_hash=parent["hash"],
                             category="moviemuse-new",tags=parent["run"],save_path=str(self.slot.source.parent))
        post.update_task(old_task["id"],status="completed")
        parent.update(task=old_task["id"],record=rec,product_size=t.stat().st_size,
                      final_caption=dict(item="jfID",digest=output_digest(sub)),
                      verified_decode=dict(status="verified",output_sha256=output_digest(t)),
                      change=dict(product=file_identity(t),digest=output_digest(t),subtitle_digest=output_digest(sub),
                                  subtitle=dict(identity=file_identity(sub),digest=output_digest(sub))))
        resident.save(parent)
        self.old=post.add_version(av_id=self.av,codec="av1",source_type="subscription",status="active",
                    path=str(t),file_size=t.stat().st_size,has_chinese_subtitle=True,
                    metadata=dict(task_id=parent["task"],output_sha256=output_digest(t),release_profile=
                        archive_source(release_profile(dict(title="DEMO-123 1080p",seeders=3,id="1")),rec,parent["source"],8)))
        self.row=dict(id=self.av,library_status="in_library",qb_hash=parent["hash"],jellyfin_item_id="jfID",jellyfin_path=str(t))
        self.t, self.caption = t, sub
        self.services = Mock()
        self.services.postprocess.return_value = post
        self.services.subscriptions().get_subscribed_av.return_value = [self.row]
        self.gate = Mock()
        self.gate.lookup.side_effect = lambda i: dict(id=i,codec="av1",size=t.stat().st_size,
                                                     position=3500,favorite=True,played=False)
        self.gate.subtitle_proof.side_effect = lambda item,digest: (
            dict(item="jfID",digest=digest,index=0) if output_digest(sub)==digest else None)
        self.gate.idle.return_value=True
        self.enterContext(patch.object(trial,"check_settings",return_value={"qbittorrent":{}}))


class Acquisition(_Baseline):
    """Use the real selection, binding and POST logic against an in-memory qB transport."""
    def setUp(self):
        super().setUp()
        self.armed = dict(standard=True,resident=True,run="mmdev-"+"3"*16,worker="worker",
                          created=2,phase="armed",excluded=[],excluded_hashes=[])
        self.enterContext(patch.object(trial,"available_state",side_effect=lambda:dict(self.armed)))
        self.enterContext(patch.object(trial,"read",return_value={}))
        self.enterContext(patch.object(standard_runner,"playback",side_effect=lambda *a:nullcontext(self.gate)))
        self.enterContext(patch.object(standard_runner,"seed_receipt"))
        self.search = Mock(return_value={"connected":True,"results":[
            dict(title="DEMO-123 LTX 1080p",id="12",seeders=3,size="3 GB")]})
        self.blob = bencode({b"info":{b"name":b"DEMO-123-LTX.mp4",b"private":1,b"length":8}})
        self.digest = torrent_info_hash(self.blob)
        self.enterContext(patch.object(upgrades,"download_mteam_torrent",return_value=(self.blob,"ignored")))
        self.calls, self.error, self.exists = [], False, False
        self.client = TorrentClient(self.services)
        fixture = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.reply)))
        self.enterContext(patch.object(TorrentClient,"with_qbittorrent_client",
            side_effect=lambda url,cfg,fn,**kw:fn(fixture,"test")))

    def reply(self, request):
        method = request.url.path.rsplit("/",1)[-1]
        self.calls.append((request.method,method))
        root = "/media/moviemuse/downloads"
        if method == "info":
            self.assertEqual(request.url.params["hashes"],self.digest)
            return httpx.Response(200,json=[dict(hash=self.digest,category="moviemuse-new",auto_tmm=False,
                private=True,state="downloading",tags="馒头",save_path=root+"/"+self.armed["run"])] if self.exists else [])
        if method == "categories":
            return httpx.Response(200,json={"moviemuse-new":{"savePath":root}})
        self.assertEqual((request.method,method),("POST","add"))
        self.assertIn(self.blob,request.content)
        self.assertNotIn(b'name="tags"',request.content)
        self.assertIn((root+"/"+self.armed["run"]).encode(),request.content)
        self.assertNotIn(self.parent["run"].encode(),request.content)
        self.exists = True
        if self.error:
            raise httpx.ReadTimeout("lost reply")
        return httpx.Response(200,text="Ok.")

    def submit(self):
        return upgrades.enqueue(self.services,self.client,self.search,self.parent)

    def confirm(self):
        job, = resident.active()
        self.assertEqual(job["phase"],"confirming")
        upgrade_runner.UpgradeJob(self.services,self.client,Mock(),Mock(),job).tick()
        self.assertEqual(job["phase"],"downloading")
        self.assertEqual(self.post.get_qb_torrent(self.digest)["task_id"],job["task"])
        self.assertEqual(self.post.get_qb_torrent(self.parent["hash"])["task_id"],self.parent["task"])
        self.assertEqual(self.calls.count(("POST","add")),1)
        self.assertEqual(self.row["qb_hash"],self.parent["hash"])
        self.assertEqual(self.t.read_bytes(),b"old_av1")
        self.assertEqual(self.caption.read_bytes(),b"old_sub")
        self.assertEqual(self.post.active_version(self.av)["id"],self.old["id"])
        self.assertEqual(self.submit(),"busy")

    def test_new_private_seed_gets_new_task_and_never_rebinds_old_seed(self):
        self.assertEqual(self.submit(),"submitted")
        self.confirm()

    def manual(self, **payload):
        return manual_wash.request(self.services, self.client, self.search, dict(av=self.av, **payload))

    def selection(self, mode="smart", *, detached=False):
        result = self.manual(action="compare", mode=mode)
        self.assertFalse(self.calls)
        self.assertEqual(result["candidate_only"], detached)
        item = result["results"][0]
        self.assertTrue(item["allowed"], result)
        return dict(action="submit", confirmed=True, mode=mode, binding=result["binding"],
                    candidate_only=detached, expires=result["expires"],
                    torrent_id=item["torrent_id"], identity=item["identity"])

    def test_manual_no_cohort_no_profile_and_no_global_automation(self):
        resident.set_auto(False)
        self.parent.pop("watch_id")
        resident.save(self.parent)
        release_policy.save(dict(settings={"automatic":False},revision=release_policy.load()["revision"]))
        self.row.update(mteam_torrent_id="1", mteam_torrent_title="DEMO-123 1080p")
        with self.post._connect() as db:
            db.execute("UPDATE media_versions SET metadata_json=json_remove(metadata_json,'$.release_profile')")
        payload = self.selection()
        self.assertEqual(self.manual(**payload)["status"], "submitted")
        self.assertFalse(resident.automatic())
        job, = resident.active()
        self.assertFalse(job["automatic"])
        self.assertFalse(job["watch_id"])
        self.assertFalse(job["upgrade"]["manual"]["candidate_only"])
        self.confirm_manual(job)
        with self.assertRaises(HTTPException):
            self.manual(**payload)
        self.assertEqual(self.calls.count(("POST", "add")), 1)

    def confirm_manual(self, job):
        runner = upgrade_runner.UpgradeJob(self.services,self.client,Mock(),Mock(),job)
        runner.tick()
        self.assertEqual(job["phase"], "downloading")
        self.assertEqual(self.post.get_qb_torrent(self.parent["hash"])["task_id"], self.parent["task"])
        self.assertEqual(self.t.read_bytes(), b"old_av1")
        return runner

    def test_historical_independent_candidate_stops_before_staging(self):
        self.parent["final_caption"] = {}
        resident.save(self.parent)
        payload = self.selection(detached=True)
        with self.assertRaises(HTTPException):
            self.manual(**dict(payload, candidate_only=False))
        self.assertTrue(self.manual(**payload)["candidate_only"])
        job, = resident.active()
        runner = self.confirm_manual(job)
        self.post.update_task(job["task"], status="downloading")
        runner.step("stage","fixture",source="DEMO-123-LTX.mp4",size=8)
        with patch.object(upgrade_runner, "seed_receipt") as seed, patch.object(upgrade_files,"plan") as stage:
            runner.tick()
            seed.assert_called_once()
            stage.assert_not_called()
        self.assertTrue(job["candidate_saved"])
        self.assertEqual(job["phase"], "skipped")
        self.assertEqual(self.post.get_task(job["task"])["status"], "archived")
        self.assertEqual(self.post.active_version(self.av)["id"], self.old["id"])
        self.assertEqual(self.row["qb_hash"], self.parent["hash"])
        self.assertEqual(self.t.read_bytes(), b"old_av1")

    def test_subscription_without_standard_history_keeps_independent_candidate_only(self):
        resident.path(self.parent["run"]).unlink()
        with self.post._connect() as db:
            db.execute("DELETE FROM media_versions")
            db.execute("DELETE FROM qb_torrents")
            db.execute("DELETE FROM postprocess_tasks")
        self.row.pop("qb_hash")
        original = dict(self.row)
        self.assertTrue(self.manual(**self.selection(detached=True))["candidate_only"])
        job, = resident.active()
        runner = upgrade_runner.UpgradeJob(self.services, self.client, Mock(), Mock(), job)
        runner.tick()
        self.assertEqual(job["phase"], "downloading")
        task = self.post.get_task(job["task"])
        self.assertFalse(task["source_version_id"])
        progress = stages.snapshot(job, task)
        self.assertEqual([s["key"] for s in progress["stages"]], ["download", "original"])
        self.assertEqual(progress["active"], "download")
        self.post.update_task(job["task"], status="downloading")
        runner.step("stage", "fixture", source="DEMO-123-LTX.mp4", size=8)
        with patch.object(upgrade_runner, "seed_receipt") as seed, patch.object(upgrade_files, "plan") as plan:
            runner.tick()
            seed.assert_called_once()
            plan.assert_not_called()
        task = self.post.get_task(job["task"])
        stages.attach([task], resident.jobs())
        progress = task["standard_progress"]
        self.assertEqual(progress["status"], "completed")
        self.assertFalse(progress["published"])
        self.assertTrue(all(s["state"] == "done" for s in progress["stages"]))
        self.assertEqual(task["status"], "archived")
        self.assertFalse(self.post.active_version(self.av))
        self.assertEqual(self.row, original)
        self.assertEqual(self.t.read_bytes(), b"old_av1")

    def test_partial_source_snapshot_can_only_offer_independent_download(self):
        self.parent["record"].pop("original_codec")
        resident.save(self.parent)
        self.row.update(mteam_torrent_id="1", mteam_torrent_title="DEMO-123 1080p")
        with self.post._connect() as db:
            db.execute("UPDATE media_versions SET metadata_json=json_remove(metadata_json,'$.release_profile')")
        self.selection(detached=True)

    def test_source_number_conflict_allows_comparison_but_blocks_submission(self):
        payload = self.selection()
        self.row["mteam_torrent_id"] = "61"
        result = self.manual(action="compare", mode="smart")
        self.assertTrue(result["results"])
        self.assertFalse(any(r["allowed"] for r in result["results"]))
        with self.assertRaises(HTTPException):
            self.manual(**payload)
        self.assertFalse(self.calls)

    def test_manual_selection_requires_same_release_and_explicit_confirmation(self):
        payload = self.selection()
        for change in (dict(confirmed=False), dict(binding="stale"), dict(expires=0),
                       dict(expires=payload["expires"] - 120), dict(torrent_id="13"), dict(identity="0"*64)):
            with self.assertRaises(HTTPException):
                self.manual(**dict(payload, **change))
        self.search.return_value["results"][0]["title"] = "DEMO-123 4K LTX"
        with self.assertRaises(HTTPException):
            self.manual(**payload)
        self.assertEqual(resident.active(), [])
        self.assertFalse(self.calls)

    def test_explicit_4k_and_chinese_modes_and_boundaries(self):
        self.search.return_value["results"] = [
            dict(title="DEMO-123 4K", id="2", seeders=2),
            dict(title="DEMO-123 1080p 中字", id="3", seeders=3),
            dict(title="DEMO-123X 4K 中字", id="4", seeders=4),
            dict(title="DEMO-123 4K 无中字", id="5", seeders=0),
        ]
        for mode, expected in [("chinese", "3"), ("4k", "2")]:
            choices = self.manual(action="compare", mode=mode)["results"]
            self.assertEqual([r["torrent_id"] for r in choices if r["allowed"]], [expected])
        self.assertFalse(self.calls)

    def test_tracking_honors_pause_protection_and_never_pushes(self):
        self.services.subscriptions().download_blocked.return_value = False
        self.services.subscriptions().get_settings.return_value = {}
        self.manual(action="follow", mode="smart")
        for _ in range(2):
            manual_wash.scan_watches(self.services, self.search, "2026-01-01 22:00")
        self.assertEqual(self.search.call_count, 1)
        self.assertEqual(manual_wash.watches()[self.av]["status"], "found")
        self.services.subscriptions().download_blocked.return_value = True
        manual_wash.scan_watches(self.services, self.search, "2026-01-02 22:00")
        self.assertEqual(manual_wash.watches()[self.av]["status"], "paused")
        self.manual(action="stop")
        self.assertFalse(manual_wash.watches())
        self.assertFalse(self.calls)

    def test_lost_post_ack_only_rechecks_hash(self):
        self.error=True
        with self.assertRaises(httpx.ReadTimeout):
            self.submit()
        self.confirm()

    def test_known_qb_hash_is_not_adopted(self):
        self.exists = True
        with self.assertRaises(ValueError):
            self.submit()
        self.assertEqual(self.calls,[("GET","info")])
        self.assertEqual(resident.active(),[])
        self.assertIsNone(self.post.get_qb_torrent(self.digest))


class Upgrade(_Baseline):
    def setUp(self):
        super().setUp()
        post,parent,t=self.post,self.parent,self.t
        base=dict(version=self.old["id"],run=parent["run"],hash=parent["hash"],item="jfID")
        self.job=job=dict(resident=True,standard=True,automatic=True,phase="stage",created=2,started=3,av=self.av,
                run="mmdev-"+"2"*16,worker="worker",watch_id=parent["watch_id"],hash="b"*40,
                source="DEMO-123-LTX.mp4",size=8,upgrade=base)
        self.newslot,self.product=standard.paths(job)
        self.newslot.source.parent.mkdir(parents=True)
        self.newslot.source.write_bytes(b"NEW_VIDEO"[:8])
        self.assertEqual(self.newslot.target,t)
        profile=release_profile(dict(title="DEMO-123 1080p LTX",id="2",seeders=2),job["source"])
        profile["torrent_hash"]=job["hash"]
        task=post.create_task(av_id=self.av,task_type="standard_upgrade",source_version_id=self.old["id"],
                    target_codec="av1",needs_subtitle=True,data=dict(upgrade=base,release_profile=profile))
        self.id=task["id"]
        post.bind_qb_torrent(task_id=self.id,av_id=self.av,torrent_hash=job["hash"],
                             category="moviemuse-new",tags=job["run"],save_path=str(self.newslot.source.parent),
                             status="downloading")
        job["task"]=self.id
        resident.save(job)
        s=self.services
        def update(av,payload):
            self.row.update(payload)
            return self.row
        s.subscriptions().update_av_download.side_effect=update
        self.enterContext(patch.object(upgrade_runner,"playback",side_effect=lambda *a:nullcontext(self.gate)))
        self.enterContext(patch.object(upgrade_runner,"seed_receipt"))
        def probe(path):
            return dict(format={"duration":100},streams=[dict(codec_type="video",
                        codec_name="av1" if path==t else "h264",height=1080,width=1920),dict(codec_type="audio")])
        self.enterContext(patch.object(upgrade_files,"run_ffprobe",side_effect=probe))
        self.enterContext(patch.object(upgrade_files,"check_av1_streams",return_value=100))
        self.runner=upgrade_runner.UpgradeJob(s,Mock(),Mock(),Mock(),job)
        self.enterContext(patch.object(upgrade_runner.UpgradeJob,"torrent",
            return_value=dict(state="uploading",size=8,completed=8,amount_left=0,progress=1,content_path=str(self.newslot.source))))

    def stage(self):
        self.runner.tick()
        self.assertEqual(self.job["phase"],"processing")
        product=self.product
        product.parent.mkdir(parents=True)
        product.write_bytes(b"new_av1_bytes")
        self.sub=product.with_suffix(".zh-CN.srt")
        self.sub.write_text("1\n00:00:02,000 --> 00:00:05,000\n字幕\n",encoding="utf-8")
        self.sub.with_suffix(".vtt").write_text("WEBVTT\n\n00:00:02.000 --> 00:00:05.000\n字幕\n",encoding="utf-8")
        receipt=dict(worker_id="worker",job_id="d"*32,task_id=self.id,output_sha256=output_digest(product),
                     size=product.stat().st_size,protocol_version=1)
        self.post.update_task(self.id,status="subtitle_processing",data=dict(worker_id="worker",worker_protocol=1,
                              worker_job_id=receipt["job_id"],worker_done=receipt))
        media=Mock()
        media.cleanup_postprocess_subtitle_artifacts.return_value={}
        subvalidation=dict(ok=True,path=str(self.sub),video_duration=100,cue_count=1)
        validate=Mock(return_value=dict(ok=True,path=str(product),file_size=product.stat().st_size))
        service=activation.MediaActivation(self.services,media,Mock(),Mock(),Mock(),Mock(return_value=subvalidation),validate)
        with patch.object(activation,"ensure_managed_subtitle_product",return_value=str(self.sub)), \
             patch.object(activation,"ensure_managed_vtt_product",return_value=str(self.sub.with_suffix(".vtt"))), \
             patch.object(activation,"move_postprocess_source_to_trash") as seed_trash, \
             patch.object(activation,"move_managed_version_to_trash") as old_trash:
            result=service.validate_and_activate_postprocess_task(self.id,output_path=str(product),subtitle_path=str(self.sub))
            self.assertEqual(result.get("status"),"completed",result)
            old_trash.assert_not_called()
            seed_trash.assert_not_called()
        self.assertEqual(self.post.active_version(self.av)["id"],self.old["id"])
        self.runner.tick()
        self.assertEqual(self.job["phase"],"publish")
        self.runner.step("publish","verified",verified_decode=dict(receipt,status="verified",mode="sample"))
        self.runner.tick()
        self.assertEqual(self.job["phase"],"commit")
        self.assert_original()

    def assert_original(self):
        self.assertEqual(self.t.read_bytes(),b"old_av1")
        self.assertEqual(self.caption.read_bytes(),b"old_sub")
        self.assertEqual(self.post.active_version(self.av)["id"],self.old["id"])
        self.assertEqual(self.row["qb_hash"],self.parent["hash"])

    def assert_seeds(self):
        self.assertEqual(self.slot.source.read_bytes(),b"ORIGINAL")
        self.assertEqual(self.newslot.source.read_bytes(),b"NEW_VIDE")
        for slot,j in ((self.slot,self.parent),(self.newslot,self.job)):
            self.assertEqual(slot.source.stat().st_nlink,1)
            qb=self.post.get_qb_torrent(j["hash"])
            self.assertEqual((qb["tags"],qb["task_id"]),(j["run"],j["task"]))

    def playback(self):
        versions = PlaybackVersions(self.post, resident.jobs(), self.post.list_tasks(limit=None))
        return versions.resolve(str(self.t), ["jfID"], [self.row])

    def test_run_wait_for_idle_and_confirm_same_path_and_two_unchanged_seeds(self):
        self.stage()
        self.gate.idle.return_value=False
        self.runner.tick()
        self.assertEqual(self.job["phase"],"commit")
        self.assert_original()
        self.gate.idle.return_value=True
        self.runner.tick()
        self.assertEqual(self.job["phase"],"indexing")
        self.assertEqual(self.post.active_version(self.av)["id"],self.old["id"])
        self.runner.tick()
        self.assertEqual(self.job["phase"],"done")
        self.assertEqual(self.row["qb_hash"],self.job["hash"])
        self.assertEqual(self.row["jellyfin_item_id"],"jfID")
        self.assertEqual(self.t.read_bytes(),self.product.read_bytes())
        self.assertEqual(self.caption.read_bytes(),self.sub.read_bytes())
        self.assert_seeds()
        old=self.post.get_version(self.old["id"])
        self.assertEqual(Path(old["path"]).read_bytes(),b"old_av1")
        self.assertEqual(Path(old["metadata"]["retained_subtitle"]).read_bytes(),b"old_sub")
        self.assertEqual(len(list(self.t.parent.glob("*.mp4"))),1)
        self.assertEqual(len(list(self.t.parent.glob("*.srt"))),1)
        self.assertEqual(self.post.active_version(self.av)["metadata"]["release_profile"]["edition"],"LTX")
        result = self.playback()
        self.assertFalse(result.problem, result.problem)
        self.assertEqual(result.current.job["task"], self.id)
        self.assertEqual([v.version["id"] for v in result.previous], [self.old["id"]])

    def test_manual_upgrade_reuses_verified_switch_without_enrollment(self):
        self.parent.pop("watch_id")
        resident.save(self.parent)
        resident.set_auto(False)
        self.job["watch_id"] = None
        self.job["automatic"] = False
        with self.post._connect() as db:
            db.execute("UPDATE media_versions SET metadata_json=json_remove(metadata_json,'$.release_profile') WHERE id=?",
                       (self.old["id"],))
        self.job["upgrade"]["manual"] = dict(av=self.av, parent=self.parent["run"],
            parent_revision=self.parent["revision"], mode="smart", revision=release_policy.load()["revision"],
            previous=self.old["metadata"]["release_profile"], selected="2", candidate_only=False)
        self.post.update_task(self.id, data={"upgrade": self.job["upgrade"]})
        resident.save(self.job)
        self.test_run_wait_for_idle_and_confirm_same_path_and_two_unchanged_seeds()
        self.assertEqual(self.post.get_version(self.old["id"])["metadata"]["release_profile"]["torrent_hash"],
                         self.parent["hash"])
        self.assertFalse(release_policy.describe()["following"])

    def test_upgrade_with_late_artwork_keeps_both_seeds_and_rejects_wrong_number(self):
        self.t.with_name("fanart.jpg").unlink()
        self.t.with_name("poster.jpg").write_bytes(b"\xff\xd8\xffupdated")
        self.stage()
        self.gate.idle.return_value = True
        nfo = self.t.with_suffix(".nfo")
        nfo.write_text("<movie><num>OTHER-123</num></movie>")
        with self.assertRaisesRegex(ValueError, "OTHER-123"):
            self.runner.tick()
        self.assert_original()
        self.assert_seeds()
        nfo.write_text("<movie><num>DEMO-123</num><title>New</title></movie>")
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.job["phase"], "done")
        self.assertEqual(self.caption.read_bytes(), self.sub.read_bytes())
        self.assert_seeds()

    def test_recover_between_two_renames(self):
        self.stage()
        real=os.replace
        def crash(src,dst,*args,**kwargs):
            if dst==self.t.name:raise SystemExit
            return real(src,dst,*args,**kwargs)
        with patch.object(os,"replace",side_effect=crash), self.assertRaises(SystemExit):
            self.runner.tick()
        self.assertEqual(self.caption.read_bytes(),self.sub.read_bytes())
        self.assertEqual(self.t.read_bytes(),b"old_av1")
        fresh=upgrade_runner.UpgradeJob(self.services,Mock(),Mock(),Mock(),resident.read(self.job["run"]))
        fresh.tick()
        fresh.tick()
        self.assertEqual(fresh.job["phase"],"done")
        self.assert_seeds()

    def test_recover_after_sqlite_commit_before_final_journal(self):
        self.stage()
        self.runner.tick()
        original=self.runner.step
        def interrupt(phase,*args,**kw):
            if phase=="confirmed":raise SystemExit
            original(phase,*args,**kw)
        with patch.object(self.runner,"step",side_effect=interrupt), self.assertRaises(SystemExit):
            self.runner.tick()
        self.assertEqual(self.job["phase"],"settling")
        self.assertEqual(self.playback().stage, "switching")
        self.runner.tick()
        self.assertEqual(self.job["phase"],"done")
        self.assert_seeds()

    def test_rollback_on_wrong_subtitle(self):
        self.stage()
        self.runner.tick()
        self.gate.subtitle_proof.return_value=None
        self.gate.subtitle_proof.side_effect=None
        self.job["switch_at"]=time.time()-310
        self.runner.tick()
        self.assertEqual(self.job["phase"],"held")
        self.assert_original()
        self.assert_seeds()

    def test_no_foreign_target_overwrite_or_file_traversal(self):
        self.stage()
        self.job["change"]["files"]["video"]["stage"]="../bad"
        with self.assertRaises(ValueError):self.runner.tick()
        self.assert_original()
        self.assert_seeds()

    def test_foreign_subtitle_untouched(self):
        self.stage()
        self.caption.write_bytes(b"foreign")
        with self.assertRaises(ValueError):self.runner.tick()
        self.assertEqual(self.t.read_bytes(),b"old_av1")
        self.assertEqual(self.caption.read_bytes(),b"foreign")
        self.assert_seeds()

    def test_cache_mover_may_move_caption_before_or_after_video(self):
        old = self.parent["change"]["subtitle"]
        old["location"] = "cache"
        replacement = self.caption.with_name("other")
        replacement.write_bytes(self.caption.read_bytes())
        stamp = old["identity"]["mtime_ns"]
        os.utime(replacement,ns=(stamp,stamp))
        replacement.replace(self.caption)
        with patch.object(upgrade_files,"storage_location",return_value="cache"), self.assertRaises(ValueError):
            upgrade_files.inspect_current(self.newslot,self.parent)
        with patch.object(upgrade_files,"storage_location",return_value="disk4"):
            files = upgrade_files.inspect_current(self.newslot,self.parent)
            self.assertEqual(files["caption"]["old"],file_identity(self.caption))
            self.caption.write_bytes(b"bad_sub")
            os.utime(self.caption,ns=(stamp,stamp))
            with self.assertRaises(ValueError):
                upgrade_files.inspect_current(self.newslot,self.parent)
        self.assert_seeds()

    def test_stop_policy_or_lost_parent_blocks_publish(self):
        self.stage()
        resident.set_auto(False)
        with self.assertRaises(ValueError):self.runner.tick()
        self.assert_original()
        resident.set_auto(True)
        self.post.update_version(self.old["id"],status="superseded")
        with self.assertRaises(ValueError):self.runner.tick()
        self.assertEqual(self.t.read_bytes(),b"old_av1")
        self.assert_seeds()
