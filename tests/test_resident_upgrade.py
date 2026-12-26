"""P0/P1 regression: only simulated jobs and temporary files."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.controller.postprocessing import standard, instant_play
from app.controller.subscriptions import acquisition, release, trial
from app.controller.subscriptions.standard_queue import indexing_pause, StandardQueue
from app.controller.subscriptions.standard_runner import LibraryJob, completed_download
from app.controller.torrents import filter_mteam_results
from app.shared.av1_validation import DecodeVerifier, request_binding
from app.shared.compute_protocol import advertisement
from app.shared.transcode_output import output_digest, file_identity


class DownloadChecks(unittest.TestCase):
    def test_ratio_stop_needs_completion_and_all_pieces(self):
        row = dict(state="stoppedUP", max_ratio=.2, ratio=.201, progress=1, amount_left=0,
                   size=5000, completed=5000)
        self.assertFalse(completed_download(row))
        proof = dict(pieces_num=635, pieces_have=635, total_size=5000, share_ratio=.201)
        row["piece_check"] = proof
        self.assertTrue(completed_download(row))
        for change in (dict(progress=.999), dict(amount_left=1), dict(completed=4999),
                       dict(max_ratio=-1), dict(max_ratio=0), dict(ratio=.19), dict(state="missingFiles"),
                       dict(piece_check=dict(proof,pieces_have=634)), dict(piece_check=dict(proof,total_size=1)),
                       dict(piece_check=dict(proof,share_ratio=.195))):
            self.assertFalse(completed_download({**row,**change}))
        self.assertTrue(completed_download(dict(row,state="queuedUP",piece_check=None)))


class Ranking(unittest.TestCase):
    def test_smart_order_all_tiers_and_source_archive(self):
        rows = [dict(title=f"AA-123 [{edition}]{language}", seeders=99 if edition == "普通" else 1)
                for edition in release.EDITIONS for language in ("中字", "")]
        self.assertEqual(release.rank_releases(rows[::-1]), rows)
        self.assertEqual([release.release_profile(j)["tier"] for j in rows], list(range(1, 11)))
        p = release.release_profile(dict(title="AA-123", labels=["AI破解"], smallDescr="https://token.invalid"),
                                    "dir/AA-123_LtX.mkv")
        self.assertEqual((p["edition"], p["strategy"], p["description"]), ("LTX","智能追新",""))
        a = release.archive_source(p, dict(hash="q", original_codec="hevc", sha256="orig"), "x/AA-123.mkv", 9000)
        self.assertFalse(a["source_chinese"])
        self.assertEqual((a["source_bytes"],a["source_codec"],a["source_sha256"]), (9000,"hevc","orig"))

    def test_tags_boundaries_and_false_positives(self):
        for title in ("XLTX", "LTX2", "非LTX", "notltx", "普通 AV1 无中字"):
            self.assertEqual(release.release_profile({"title": title})["tier"], 10)
        self.assertEqual(release.release_profile({"labels":["ＬＴＸ","破解","中字"]})["tier"],1)
        self.assertEqual(release.release_profile({"smallDescr":"流出 无码 中文字幕"})["tier"], 5)
        self.assertEqual(release.release_profile({"title":"AA-123-LTX 无字幕"})["tier"],2)

    def test_filters_then_quality_then_size_then_seeds(self):
        a = dict(title="AA-123-LTX", size=3000, seeders=1)
        rows = [dict(a, seeders=0, labels=["中字"]), dict(a, seeders=19), dict(a, size=4500),
                dict(a, standard="1080p"), dict(a, labels=["4K"])]
        self.assertEqual(release.rank_releases(rows), rows[1:][::-1])
        self.assertEqual(filter_mteam_results(release.rank_releases(rows), {"only_uhd":True}),rows[-1:])

    def test_new_subscription_does_not_push_invalid_ltx_or_touch_existing_torrent(self):
        services, search, library, selection, client, wash = [Mock() for _ in range(6)]
        flow = acquisition.SubscriptionAcquisition(services,search,library,selection,client,wash)
        av = dict(id="AA-123", library_status="not_in_library")
        library.reconcile_subscription_existing_media.return_value = (av,None)
        library.refresh_subscription_library_status.return_value = av
        selection.actor_limit_verification.return_value = {"ok":True, "payload":av}
        services.postprocess().find_active_task.return_value = None
        rows = [dict(id="1",title="AA-123",seeders=300),dict(id="2",title="AA-123_LTX",seeders=1),
                dict(id="3",title="AA-123 LTX 中字",seeders=2),dict(id="4",title="AA-1234 LTX 中字",seeders=50)]
        search.return_value = {"results":rows}
        state = dict(resident=True,hash="new")
        wash.create_subscription_postprocess_task.return_value = {"id":"test"}
        services.subscriptions().update_av_download.return_value = {"qb_hash":"new"}
        client.add_new_trial.return_value = {"hash":"new", "status":"ok"}
        with patch.object(trial,"check_settings"), patch.object(trial,"download_config"), patch.object(trial,"update"), \
             patch.object(acquisition,"download_mteam_torrent",side_effect=[(b"multi","a"),(b"single","b")]) as get, \
             patch.object(acquisition,"validate_standard_content",side_effect=[ValueError, "AA-123-LTX.mp4"]), \
             patch.object(acquisition.SubscriptionAcquisition,"bind_qb_to_postprocess_task",return_value={"status":"bound"}):
            flow.download_av_from_mteam(av,single_trial=state)
        self.assertEqual([c.args[0] for c in get.call_args_list],["3","2"])
        client.add_new_trial.assert_called_once()
        self.assertEqual(client.add_new_trial.call_args.args[0],b"single")
        client.add_torrent_to_qbittorrent.assert_not_called()
        recorded = [c.kwargs["data"]["release_profile"] for c in services.postprocess().update_task.call_args_list
                    if "release_profile" in c.kwargs.get("data",{})]
        self.assertEqual(recorded[0]["tier"],2)


class FullDecode(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.product = self.root / "item.mp4"
        self.product.write_bytes(b"video")
        self.job = dict(task_id="task",worker_id="worker",id="a"*32,status="worker_done",target_codec="av1",
                        output_path=str(self.product),publication=file_identity(self.product),
                        output_sha256=output_digest(self.product))
        self.binding = request_binding(self.job,"worker")
        self.v = DecodeVerifier()

    def request(self):
        return self.v.request(self.job, self.binding, "worker", [self.root])

    def wait(self):
        for i in range(200):
            if self.v.active is None:
                return self.request()
            time.sleep(.01)
        self.fail("decode did not finish")

    def test_refuse_unbound_job_or_path(self):
        for payload in (dict(self.binding,task_id="wrong"),dict(self.binding,path="other"),
                        dict(self.binding,output_sha256="bad"),dict(self.binding,worker_id="wrong")):
            with self.assertRaises(HTTPException):
                self.v.request(self.job,payload,"worker",[self.root])
        with self.assertRaises(HTTPException):
            self.v.request(self.job,self.binding,"worker",[self.root/"other"])
        self.assertIsNone(self.v.active)

    def test_single_flight_cached_by_publication(self):
        go = threading.Event()
        with patch("app.shared.av1_validation.decode_file",side_effect=lambda p:go.wait(3)) as decode:
            self.assertEqual(self.request()["status"],"running")
            self.assertEqual(self.request()["status"],"running")
            other = dict(self.job,id="b"*32)
            self.assertEqual(self.v.request(other,request_binding(other,"worker"),"worker",[self.root])["status"],"busy")
            go.set()
            self.assertEqual(self.wait()["status"],"verified")
            self.assertEqual(self.request()["status"],"verified")
            decode.assert_called_once()
            time.sleep(.02)
            self.product.write_bytes(b"other")
            self.request()
            self.assertEqual(self.wait()["status"],"failed")

    def test_bad_decode_cannot_succeed(self):
        with patch("app.shared.av1_validation.decode_file",side_effect=ValueError):
            self.request()
            self.assertEqual(self.wait()["status"],"failed")

    def test_controller_offline_wrong_receipt_then_verified(self):
        status = dict(advertisement(), online=True, worker_id="worker")
        compute=Mock()
        job=dict(av="AA-123",run="run",task="task",worker="worker",hash="q")
        data=dict(worker_job_id=self.job["id"],worker_done=self.binding,worker_id="worker",
                  worker_protocol=1,instant_play=dict(run="run"))
        task=dict(data=data,id="task",status="completed",output_path=str(self.product))
        with patch.object(trial,"check_settings",return_value={}):
            runner=LibraryJob(Mock(),Mock(),compute,Mock(),job)
        runner.step=Mock()
        compute.status.return_value=dict(status,online=False)
        runner.verify_decode(task,self.product)
        compute.post.assert_not_called()
        compute.status.return_value=status
        compute.post.return_value=dict(self.binding,status="verified",task_id="other")
        with self.assertRaises(ValueError):
            runner.verify_decode(task,self.product)
        result = dict(self.binding, policy="adaptive-v1", mode="sample", progress=1,
                      decoder="cpu", samples=[{"frames":300}]*3)
        compute.post.return_value=dict(result,status="verified")
        runner.verify_decode(task,self.product)
        self.assertEqual(runner.step.call_args.kwargs["verified_decode"]["status"],"verified")
        compute.post.return_value=dict(result,status="failed")
        runner.verify_decode(task,self.product)
        self.assertEqual(runner.step.call_args.args[0],"held")

    def test_realtime_index_gap_and_deploy_drain(self):
        batch=[dict(phase="metadata",linked_at=50+i) for i in range(5)]
        self.assertTrue(indexing_pause(batch,60))
        self.assertFalse(indexing_pause(batch,210))
        queue=StandardQueue(*[Mock() for _ in range(6)])
        queue.reload_pending=True
        queue.run=Mock(return_value=True)
        jobs=[dict(run=s,phase=s,created=1) for s in ("stage","publish","processing","indexing","downloading")]
        with patch("app.controller.subscriptions.resident.active",return_value=jobs):
            queue.tick()
        self.assertEqual({c.args[0] for c in queue.run.call_args_list},{"poll","confirm"})

    @unittest.skipUnless(os.name=="posix","Linux hardlinks")
    def test_stat_cache_and_remote_decode_switch(self):
        self.enterContext(patch.object(standard,"ROOT",self.root))
        self.enterContext(patch.object(standard,"run_ffprobe",return_value={"streams":[dict(codec_type="video",codec_name="h264")]}))
        job=dict(run="mmdev-"+"a"*16,av="AA-123",source="AA-123.mp4",hash="q",size=6)
        slot,product=standard.paths(job)
        slot.source.parent.mkdir(parents=True)
        slot.target.parent.parent.mkdir()
        slot.source.write_bytes(b"source")
        with patch.object(standard,"output_digest",wraps=output_digest) as digest:
            record=standard.expose(slot,standard.plan(slot,job))
            standard.refresh(slot,record)
            self.assertEqual(digest.call_count,1)
        proof=dict(self.binding,status="verified")
        with self.assertRaises(ValueError):
            slot.switch(record,self.product,self.binding["output_sha256"],lambda:True,verified_decode=dict(proof,size=7))
        with patch.object(instant_play,"check_av1_streams") as probe, patch.object(instant_play.subprocess,"run") as decode:
            change=slot.switch(record,self.product,self.binding["output_sha256"],lambda:True,verified_decode=proof)
            probe.assert_called_once()
            decode.assert_not_called()
        self.assertTrue(slot.settle(record,change))
        self.assertEqual(slot.source.read_bytes(),b"source")
        self.assertEqual(slot.target.read_bytes(),b"video")
