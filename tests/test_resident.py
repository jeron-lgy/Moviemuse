"""Isolated restart and Unraid move cases. No live services."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.controller.postprocessing import standard, instant_play
from app.controller.postprocessing.qbittorrent import validate_standard_content
from app.controller.postprocessing.recovery import TaskRecovery
from app.controller.subscriptions import trial, resident
from app.controller.subscriptions.standard_runner import LibraryJob
from app.controller.subscriptions.standard_queue import StandardQueue, indexing_pause
from fastapi import HTTPException


class QueueTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_INSTANCE_ID="unraid-dev",
            MOVIEMUSE_STANDARD="1", MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        self.enterContext(patch.multiple(trial, ROOT=path, STATE=path/"state.json"))
        trial.write_json(trial.STATE, dict(phase="done",worker="device",library_id="id",jellyfin_url="http://jf",
                                          excluded=["OLD-001"], excluded_hashes=[]))
        self.enterContext(patch.object(trial, "check_standard"))
        self.sub = Mock()
        self.sub.is_av_subscribed.return_value = False

    def test_burst_leaves_time_for_directory_monitor_without_stalling_links(self):
        jobs = [dict(phase="metadata",linked_at=10),dict(phase="metadata",linked_at=95)]
        self.assertFalse(indexing_pause(jobs,99))
        self.assertTrue(indexing_pause(jobs,105))
        self.assertFalse(indexing_pause(jobs,245))
        self.assertFalse(indexing_pause([dict(phase="processing",linked_at=10)],120))

    def test_duplicate_views_must_still_have_one_exact_physical_root(self):
        path = "/media/moviemuse/library"
        views = [{"Locations": [path, "/media/study3"]}, {"Locations": [path + "/"]}]
        self.assertTrue(trial.library_scope(views))
        for other in ("/media", "/media/moviemuse/downloads", path + "/other", "/media/moviemuse/processing"):
            self.assertFalse(trial.library_scope(views + [{"Locations": [other]}]))

    def test_resident_has_no_legacy_transfer_or_heartbeat_dependency(self):
        from devtools import unraid_server
        heartbeat = trial.ROOT / ".trial-online"
        self.assertFalse(heartbeat.exists())
        self.assertFalse(trial.transfer({}))
        self.assertFalse(heartbeat.exists())
        self.assertTrue(trial.eligible_state("AA-123", self.sub)["resident"])
        (trial.ROOT / "active").write_text("v")
        with patch.object(unraid_server, "ROOT", trial.ROOT), patch.object(unraid_server, "jobs_busy", return_value=False):
            for live, standard, enabled in ((True, True, False), (True, False, True),
                                             (False, True, False), (False, False, False)):
                with self.subTest(live=live, standard=standard), patch.object(resident, "enabled", return_value=standard):
                    status = unraid_server.version_status("v", True, live, resident)
                    self.assertIs(status["trial_enabled"], enabled)
                    self.assertIs(status["resident"], standard)
                    self.assertFalse(status["busy"] or status["pending"])

    def test_tracker_label_cannot_grant_or_confuse_task_ownership(self):
        job = trial.reserve("AA-123", self.sub)
        trial.update(job, "downloading", task="ours", hash="a"*40)
        run = job["run"]
        path = "/media/moviemuse/downloads/" + run
        item = dict(hash=job["hash"], auto_tmm=False, category="moviemuse-new", tags=run,
                    save_path=path, content_path=path + "/AA-123.mp4")
        for value in ("", "馒头", "自定义, 馒头", run, run + ", 馒头", "馒头," + run, run + ",other"):
            data = dict(item, tags=value)
            with self.subTest(tags=value):
                self.assertEqual(str(trial.validate_torrent(data, job)), path)
                self.assertEqual(data["tags"], value)
        for tags in (None, [run], run.upper()+", 馒头", "mmstd-"+"c"*16,
                     run + ", mmdev-" + "b"*16, run + "," + run,
                     run + ",馒头,馒头", run + ",", run + ",馒头\n"):
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                trial.validate_torrent(dict(item, tags=tags), job)
        labeled = dict(item, tags="")
        for change in (dict(hash="b"*40), dict(save_path=path + "-other"), dict(content_path=path + "/../old"),
                       dict(auto_tmm=True), dict(category="other")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                trial.validate_torrent(dict(labeled, **change), job)
        with self.assertRaises(ValueError):
            trial.validate_torrent(labeled, dict(job, hash=""))

    def test_site_tag_survives_recovery_but_conflicting_tags_explain_the_hold(self):
        job = trial.reserve("AA-123", self.sub)
        trial.update(job, "downloading", task="ours", hash="a"*40, failures=2)
        services = Mock()
        services.subscriptions().get_subscribed_av.return_value = [dict(id=job["av"], qb_hash=job["hash"])]
        post = services.postprocess()
        post.get_task.return_value = dict(task_type="subscription", av_id=job["av"],
                                         status="downloading", torrent_hash=job["hash"])
        binding = dict(task_id="ours", av_id=job["av"], category="moviemuse-new", tags="馒头, " + job["run"])
        post.get_qb_torrent.return_value = binding
        queue = StandardQueue(services, Mock(), Mock(), Mock(), Mock(), Mock())
        with patch.object(trial, "check_settings", return_value={}):
            runner = LibraryJob(services, queue.client, queue.compute, queue.dispatch, job)
            self.assertEqual(runner.owned(), post.get_task.return_value)
            post.get_qb_torrent.return_value = dict(binding, tags=binding["tags"] + ",mmstd-" + "e"*16)
            with self.assertRaises(ValueError):
                runner.owned()
            post.get_qb_torrent.return_value = binding
            path = "/media/moviemuse/downloads/" + job["run"]
            other = dict(binding, tags=binding["tags"] + ",mmstd-" + "e"*16, hash=job["hash"],
                         auto_tmm=False, save_path=path, content_path=path + "/AA-123.mp4")
            with patch.object(trial, "poll", side_effect=lambda *args: trial.validate_torrent(other, job)):
                queue.advance(job)
        held = resident.read(job["run"])
        self.assertEqual((held["phase"], held["resume"]), ("held", "downloading"))
        self.assertEqual(held["message"], "待核对 · qB 任务标识或下载目录不匹配，拒绝接管")
        post.bind_qb_torrent.assert_not_called()
        queue.dispatch.assert_not_called()

    def test_resume_only_bound_jobs_without_another_post(self):
        services = Mock()
        job = trial.reserve("AA-123", self.sub)
        trial.update(job,"held",task="new",hash="abc",resume="adding")
        with self.assertRaises(HTTPException):
            resident.resume(services,job["av"])
        trial.update(job,"held",resume="stage")
        task = dict(task_type="subscription",av_id="AA-123",torrent_hash="other",status="downloading")
        services.postprocess().get_task.return_value = task
        with self.assertRaises(HTTPException):
            resident.resume(services,job["av"])
        task["torrent_hash"] = "abc"
        with self.assertRaisesRegex(HTTPException, "任务关联已变化"):
            resident.resume(services, job["av"], "stale")
        self.assertEqual(resident.read(job["run"])["phase"], "held")
        resident.resume(services, job["av"], "new")
        self.assertEqual(resident.read(job["run"])["phase"],"stage")
        services.postprocess().update_task.assert_not_called()

    def test_repair_only_rejoins_the_exact_held_subscription(self):
        job=trial.reserve("AA-123",self.sub)
        trial.update(job,"held", task="task", hash="hash", worker="w", record={"owner":"proof"},
                     resume="processing", subtitle_hold="first")
        previous=dict(task_type="subscription",id="task",av_id="AA-123",torrent_hash="hash",
                      data=dict(instant_play=dict(run=job["run"],owner="proof"), worker_id="w",
                                subtitle_job_id="first",version_id="v",subtitle_failure={"error_code":"subtitle_failed"}))
        data=dict(previous["data"],subtitle_job_id="second", subtitle_worker_id="w",
                  subtitle_repair_target={"version_id":"v"},subtitle_repair_only=True)
        current=dict(previous,data=data,status="subtitle_processing")
        for update in (dict(torrent_hash="old"),dict(id="unknown"),dict(av_id="BB-123"),
                       dict(data=dict(data,subtitle_worker_id="other")),dict(data=dict(data,subtitle_job_id="first")),
                       dict(data=dict(data,subtitle_repair_target={"version_id":"changed"}))):
            self.assertFalse(resident.resume_subtitle_repair(previous,dict(current,**update)))
        self.assertEqual(resident.read(job["run"])["phase"],"held")
        self.assertTrue(resident.resume_subtitle_repair(previous,current))
        self.assertFalse(resident.resume_subtitle_repair(previous,current))
        self.assertEqual(resident.read(job["run"])["phase"],"processing")
        latest=resident.read(job["run"])
        latest.pop("subtitle_hold")
        trial.update(latest,"held",message="原片有冲突")
        self.assertFalse(resident.resume_subtitle_repair(previous,current))
        trial.update(latest,"held",message="原片可播，字幕失败。请在任务中心补做字幕，完成后重新核对")
        self.assertTrue(resident.resume_subtitle_repair(previous,current))

    def test_manual_only_resubscription_overrides_historical_enrollment(self):
        trial.write_json(trial.ROOT/"eligible.json",["OLD-001"])
        resident.set_enrollment("OLD-001",False)
        self.assertNotIn("OLD-001",resident.enrolled())
        resident.set_enrollment("OLD-001",True)
        self.assertIn("OLD-001",resident.enrolled())

    def test_compact_catalog_number_retains_suffix_and_exact_match(self):
        from app.controller.torrents import bencode
        number = "DEMO001B"
        trial.write_json(trial.ROOT/"eligible.json",[number])
        self.sub.get_subscribed_av.return_value = [dict(id=number,download_status="not_found")]
        resident.set_auto(True)
        job = trial.reserve(number,self.sub,existing=True,automatic=True)
        filename = number+"-LTX.mp4"
        slot, product = standard.paths(dict(job,source=filename))
        self.assertEqual((slot.target.name,product.name),("DEMO001B.mp4",)*2)
        for other in ("DEMO001","DEMO001C","DEMO001BA","DEMO001B2","XDEMO001B","DEMO-001"):
            self.assertFalse(trial.matches_title(number,dict(title=other+" 1080p")))
        self.assertTrue(trial.matches_title(number,dict(title=filename.lower())))
        def blob(name):
            return bencode({b"info":{b"name":number.encode(), b"private":1,
                b"files":[{b"path":[name.encode()], b"length":10}]}})
        self.assertEqual(validate_standard_content(blob(filename),job),filename)
        with self.assertRaises(ValueError):
            validate_standard_content(blob("DEMO001.mp4"),job)
        with self.assertRaises(HTTPException):
            trial.reserve("../DEMO001B",self.sub)
        with self.assertRaises(HTTPException):
            trial.reserve(number,self.sub,existing=True,automatic=True)

    def test_independent_jobs_hold_old_and_block_duplicate(self):
        a = trial.reserve("AA-123", self.sub)
        b = trial.reserve("BB-123", self.sub)
        self.assertNotEqual(a["run"], b["run"])
        self.assertEqual(len(resident.active()), 2)
        with self.assertRaises(HTTPException):
            trial.reserve("AA-123", self.sub)
        with self.assertRaises(HTTPException):
            trial.reserve("OLD-001", self.sub)
        stale = dict(a)
        trial.update(a, "adding", task="new", hash="abc")
        with self.assertRaises(RuntimeError):
            trial.update(stale, "done")
        self.assertEqual(resident.read(a["run"])["phase"], "adding")
        self.assertEqual(trial.read()["phase"], "done")
        self.assertEqual(trial.standard_state(), {})

    def test_resume_query_does_not_post_or_replace_old_binding(self):
        data = trial.reserve("AA-123",self.sub)
        trial.update(data,"adding",task="new",hash="hash",started=0)
        services = Mock()
        services.subscriptions.return_value.get_subscribed_av.return_value = [{"id":"AA-123"}]
        post = services.postprocess()
        post.get_task.return_value = dict(task_type="subscription", av_id="AA-123", status="mteam_searching",torrent_hash="")
        post.get_qb_torrent.return_value = {"task_id":"old"}
        with patch.object(trial,"check_settings",return_value={}):
            runner = LibraryJob(services,Mock(),Mock(),Mock(),data)
        runner.torrent = Mock(return_value=dict(tags=data["run"],category="moviemuse-new",save_path="new"))
        with self.assertRaises(ValueError):
            runner.confirm()
        post.bind_qb_torrent.assert_not_called()
        post.get_qb_torrent.return_value = None
        runner.confirm()
        post.bind_qb_torrent.assert_called_once()
        self.assertEqual(resident.read(data["run"])["phase"], "downloading")
        runner.dispatch.assert_not_called()

    def test_standard_private_and_single_movie_before_creating_task(self):
        info = {b"private":1, b"name":b"AA-123.mp4"}
        with patch("app.controller.torrents.BencodeParser") as parser:
            parser.return_value.parse.return_value = {b"info":info}
            state = dict(av="AA-123",resident=True)
            validate_standard_content(b"test",state)
            for invalid in ({b"private":0},{b"name":b"AA-124.mp4"},{b"name":b"../AA-123.mp4"},
                            {b"files":[{b"path":[b"AA-123.mp4"]},{b"path":[b"extra.avi"]}]}):
                parser.return_value.parse.return_value = {b"info":{**info,**invalid}}
                with self.assertRaises(ValueError):
                    validate_standard_content(b"test",state)

    def test_standard_recovery_only_reconciles_own_dispatch(self):
        services = Mock()
        post = services.postprocess()
        recovery = TaskRecovery(services,*[Mock() for _ in range(7)])
        job = dict(task="ours",run="test",av="AA-123",phase="processing",hash="abc",record={"owner":"stamp"})
        ours = dict(id="ours",av_id="AA-123",task_type="subscription",torrent_hash="abc",status="dispatching",
                    updated_at=0,data=dict(instant_play=dict(run="test",owner="stamp"),worker_job_id="attempt"))
        post.get_task.return_value=ours
        post.list_tasks.return_value=[dict(ours,id="old"),ours]
        post.get_qb_torrent.return_value={"task_id":"old"}
        recovery.recover_standard([job])
        post.update_task.assert_not_called()
        post.get_qb_torrent.return_value={"task_id":"ours"}
        recovery.recover_standard([job])
        post.update_task.assert_called_once()
        self.assertEqual(post.update_task.call_args.args,("ours",))
        self.assertEqual(post.update_task.call_args.kwargs["status"],"sent_to_worker")

    def test_auto_off_by_default_and_restart_uses_history(self):
        trial.write_json(trial.ROOT/"eligible.json", ["OLD-001"])
        self.sub.get_subscribed_av.return_value = [dict(id="OLD-001"), dict(id="ZZ-222",qb_hash="old")]
        services = Mock()
        services.subscriptions.return_value = self.sub
        acquire = Mock(return_value={"status":"not_found"})
        def queue():
            schedule = Mock()
            schedule.cron_matches.return_value = False
            return StandardQueue(services,Mock(),Mock(),Mock(),acquire,schedule)
        queue().scan()
        acquire.assert_not_called()
        resident.set_auto(True)
        queue().scan()
        queue().scan()
        acquire.assert_called_once()
        self.assertEqual(acquire.call_args.args[0]["id"], "OLD-001")
        resident.set_auto(False)
        self.assertFalse(resident.automatic())

    def test_cron_does_not_replay_an_unfinished_pass(self):
        trial.write_json(trial.ROOT/"eligible.json", ["AA-123", "BB-123"])
        self.sub.get_subscribed_av.return_value = [{"id":"AA-123"}, {"id":"BB-123"}]
        services = Mock()
        services.subscriptions.return_value = self.sub
        schedule = Mock()
        schedule.cron_matches.return_value = True
        acquire = Mock(return_value={"status":"not_found"})
        resident.set_auto(True)
        resident.write(resident.root()/"scan", {"minute":"2025-01-01 00:00","seen":["AA-123"]})
        queue = StandardQueue(services, Mock(), Mock(), Mock(), acquire, schedule)
        queue.scan()
        queue.scan()
        self.assertEqual([call.args[0]["id"] for call in acquire.call_args_list], ["BB-123"])

    def test_preflight_failure_does_not_take_a_dispatch_slot(self):
        services = Mock()
        services.postprocess().tasks_for_av.return_value = []
        job = trial.reserve("AA-123", self.sub)
        trial.execute(job, Mock(side_effect=TimeoutError), services)
        self.assertEqual(resident.read(job["run"])["phase"], "skipped")
        self.assertFalse(resident.active())
        self.assertIn("AA-123", resident.enrolled())
        self.assertNotIn("excluded_hashes", resident.read(job["run"]))

    def test_confirmation_and_decode_do_not_block_one_another(self):
        a = trial.reserve("AA-123", self.sub)
        b = trial.reserve("BB-123", self.sub)
        trial.update(a, "publish")
        trial.update(b, "indexing")
        queue = StandardQueue(*[Mock() for _ in range(6)])
        queue.run = Mock(return_value=True)
        queue.tick()
        self.assertEqual({call.args[0] for call in queue.run.call_args_list}, {"publish","confirm"})
        queue.threads["publish"] = Mock()
        queue.threads["publish"].is_alive.return_value = True
        self.assertFalse(queue.idle_for_reload())
        self.assertFalse(queue.draining)


@unittest.skipUnless(os.name == "posix","Unraid Linux file identity and directory handles")
class MovementTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(standard,"ROOT",root))
        self.enterContext(patch.object(instant_play,"validate_av1"))
        self.enterContext(patch.object(standard,"run_ffprobe",return_value={"streams":[{"codec_type":"video","codec_name":"h264"}]}))
        job = dict(run="mmdev-"+"a"*16, av="AA-123", source="AA-123.mp4", hash="a"*40,size=6)
        self.slot,self.product=standard.paths(job)
        source,target = self.slot.source,self.slot.target
        self.product.parent.mkdir(parents=True)
        self.product.write_bytes(b"encoded")
        self.srt = self.product.with_suffix(".zh-CN.srt")
        self.srt.write_bytes(b"subtitle")
        source.parent.mkdir(parents=True)
        source.write_bytes(b"source")
        target.parent.parent.mkdir(parents=True)
        self.plan = standard.plan(self.slot, job)
        self.record = standard.expose(self.slot,self.plan)
        for kind in ("poster","thumb","fanart"):
            target.with_name("AA-123-"+kind+".jpg").write_bytes(b"\xff\xd8\xffdata")
        target.with_suffix(".nfo").write_text("<movie><num>AA-123</num><title>AA-123 Movie</title></movie>")
        self.record["metadata"]=instant_play.metadata_receipt(target,os.geteuid(),native=True)

    def test_offline_worker_leaves_original_playable_then_verifies_and_dispatches(self):
        services, compute, dispatch = Mock(), Mock(), Mock()
        job = dict(av="AA-123", run=self.record["run"], task="task", hash="a"*40, size=6,
                   worker="device", record=self.record, revision=1)
        task = dict(status="waiting_worker", task_type="subscription", av_id=job["av"],
                    input_path=str(self.slot.source),output_path=str(self.product),
                    torrent_hash=job["hash"], data={},error_code="")
        post = services.postprocess()
        post.get_settings.return_value = {"max_concurrency":2}
        post.list_tasks.return_value = []
        post.get_task.return_value = task
        post.get_qb_torrent.return_value = dict(task_id="task", av_id=job["av"],
                                               category="moviemuse-new", tags=job["run"])
        services.subscriptions().get_subscribed_av.return_value = [dict(id=job["av"],qb_hash=job["hash"])]
        with patch.object(trial,"check_settings",return_value={}):
            runner = LibraryJob(services,Mock(),compute,dispatch,job)
        runner.torrent = Mock(return_value=dict(state="stalledUP", progress=1, amount_left=0, completed=6,
                                                size=6,content_path=str(self.slot.source)))
        product = self.product.parent.parent / "fresh" / self.product.name
        task["output_path"] = str(product)
        compute.status.return_value = {"online":False}
        runner.worker(self.slot,product,task)
        self.slot.check_original(self.record)
        dispatch.assert_not_called()
        compute.status.return_value = {"online":True,"worker_id":"device"}
        with patch.object(resident,"read",return_value=job):
            runner.worker(self.slot,product,task)
        dispatch.assert_called_once_with("task")
        self.slot.check_original(self.record)

    def test_restart_requires_a_terminal_receipt_and_preserves_partial(self):
        services, compute = Mock(), Mock()
        job = dict(av="AA-123",run=self.record["run"],task="task",hash="a"*40,size=6,
                   worker="device",record=self.record,revision=1)
        product = self.product.parent.parent / "interrupted" / self.product.name
        product.parent.mkdir()
        part = product.parent / (".moviemuse-" + "1"*32 + ".part")
        part.write_bytes(b"incomplete")
        failure = dict(id="attempt",task_id="task",status="failed",error_code="worker_interrupted",
                       worker_id="device",temporary_path=str(part),output_path=str(product))
        task = dict(id="task",status="failed",error_code="worker_interrupted",updated_at=10,
                    input_path=str(self.slot.source),output_path=str(product),
                    data=dict(instant_play=self.record,worker_job_id="attempt",
                              worker_result=failure,worker_id="device"))
        post = services.postprocess()
        post.list_versions.return_value = []
        compute.status.return_value = {"online":True,"worker_id":"device"}
        with patch.object(trial,"check_settings",return_value={}):
            runner = LibraryJob(services,Mock(),compute,Mock(),job)
        runner.verify,runner.step = Mock(),Mock()
        with patch("app.controller.worker_results.worker_snapshot") as snapshot:
            for receipt in (dict(failure,id="different"),dict(failure,status="running"),
                            dict(failure,output_sha256="published")):
                snapshot.return_value = ([receipt],True)
                with self.assertRaises(ValueError):
                    runner.worker(self.slot,product,task)
            post.update_task.assert_not_called()
            snapshot.return_value = ([failure],True)
            runner.worker(self.slot,product,task)
        post.update_task.assert_called_once()
        change=post.update_task.call_args.kwargs
        self.assertEqual(change["status"],"waiting_worker")
        self.assertEqual(change["expected_status"],"failed")
        self.assertEqual(change["expected_updated_at"],10)
        parts=change["data"]["interrupted_attempt"]["parts"]
        self.assertEqual(part.read_bytes(),b"incomplete")
        standard.check_interrupted_directory(product,parts)
        (product.parent/"other.mp4").write_bytes(b"foreign")
        with self.assertRaises(ValueError):
            standard.check_interrupted_directory(product,parts)
        runner.dispatch.assert_not_called()

    def test_resume_expose_after_crash_and_cache_move(self):
        slot = self.slot
        self.assertEqual(standard.expose(slot,self.plan)["sha256"],self.record["sha256"])
        tmp = slot.source.with_name("tmp")
        tmp.write_bytes(slot.source.read_bytes())
        slot.target.unlink()
        tmp.replace(slot.source)
        os.link(slot.source,slot.target)
        new = standard.refresh(slot,self.record)
        self.assertNotEqual(new["identity"]["inode"],self.record["identity"]["inode"])
        slot.check_original(new)
        slot.source.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            standard.refresh(slot,self.record)

    def test_split_or_foreign_link_not_accepted(self):
        slot = self.slot
        slot.target.unlink()
        slot.target.write_bytes(slot.source.read_bytes())
        with self.assertRaises(ValueError):
            standard.refresh(slot,self.record)
        slot.target.unlink()
        os.link(slot.source,slot.target)
        (slot.target.parent/".moviemuse-owner").write_text("a"*32)
        with self.assertRaises(ValueError):
            standard.refresh(slot,self.record)

    def switch(self,checkpoint):
        self.slot.switch(self.record,self.product,standard.output_digest(self.product),lambda:True,
                         subtitle_digest=standard.output_digest(self.srt),checkpoint=checkpoint)

    def test_missing_sidecars_allow_switch_but_late_conflict_retains_rollback(self):
        target = self.slot.target
        for path in (*target.parent.glob("*.jpg"), target.with_suffix(".nfo")):
            path.unlink()
        self.record = standard.refresh(self.slot, dict(self.record, item="play"))
        journal = []
        self.switch(journal.append)
        backup = target.with_name(journal[-1]["backup"])
        nfo = target.with_suffix(".nfo")
        nfo.write_text("<movie><num>BB-222</num></movie>")
        with self.assertRaisesRegex(ValueError, "BB-222"):
            standard.recover_switch(self.slot, self.record, journal[-1])
        self.assertTrue(backup.samefile(self.slot.source))
        self.assertEqual(target.read_bytes(), b"encoded")
        nfo.write_text("<movie><num>AA-123</num><title>Translated</title></movie>")
        record, change = standard.recover_switch(self.slot, self.record, journal[-1])
        self.assertTrue(self.slot.settle(record, change))
        self.assertFalse(backup.exists())
        self.assertEqual(self.slot.source.read_bytes(), b"source")

    def test_resume_after_rename_and_settle(self):
        journal=[]
        self.switch(journal.append)
        fuse=self.slot.target.with_name(".fuse_hidden0123456789abcdef")
        os.link(self.slot.source,fuse)
        with self.assertRaises(BlockingIOError):
            standard.recover_switch(self.slot,self.record,journal[-1])
        self.assertTrue(fuse.exists())
        fuse.unlink()
        record,change=standard.recover_switch(self.slot,self.record,journal[-1])
        self.assertTrue(self.slot.settle(record,change))
        _,done=standard.recover_switch(self.slot,record,journal[-1],True)
        self.assertTrue(done["settled"])
        self.assertEqual(self.slot.source.read_bytes(),b"source")

    def test_crash_just_before_rename(self):
        journal=[]
        with patch.object(os,"replace",side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.switch(journal.append)
        record,change=standard.recover_switch(self.slot,self.record,journal[-1])
        self.assertIsNone(change)
        self.slot.check_original(record)
        self.assertFalse(self.slot.target.with_suffix(".zh-CN.srt").exists())
