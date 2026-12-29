"""Disposable local receipts and byte strings. No external media, controller or GPU required."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing import history_review as controller
from app.shared import transcode
from app.shared.compute_protocol import advertisement
from app.shared.runtime import worker_id
from app.shared.sqlite_snapshots import generations
from app.shared.transcode_output import file_identity
from app.shared.transcode_store import _receipt
from app.worker import api, history_review as worker
from app.worker.worker_service import WorkerRuntimeControl


class PublicationReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media = self.root / "outputs"
        self.media.mkdir()
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.root / "worker"), COMPUTE_NODE_ONLY="1",
                                     SUBTITLE_API_TOKEN="test-only", MEDIA_DIRS=str(self.media),
                                     COMPUTE_ALLOWED_MEDIA_DIRS=str(self.media)))
        self.device = worker_id()
        self.runtime = WorkerRuntimeControl(self.root / "worker")
        self.review = worker.HistoryReview()
        self.enterContext(patch.object(worker, "worker_runtime_control", self.runtime))
        self.roots = self.enterContext(patch.object(worker, "_roots", return_value=(self.media,)))
        self.enterContext(patch.object(api, "history_review", self.review))
        self.enterContext(patch.multiple(transcode, _store=None, _storage_unavailable=False,
                                         transcode_jobs={}, _executing=set(), _waiting={}, _transcode_processes={},
                                         _last_checkpoint={}))
        self.store = transcode.initialize_transcode_jobs()
        self.post = PostprocessService(self.root / "controller")
        self.compute = Mock()
        self.compute.status.side_effect = lambda: dict(advertisement(), online=True, worker_id=self.device,
                                                       **self.runtime.snapshot())
        self.compute.post.side_effect = self.forward
        self.worker = FastAPI()
        self.subtitle_service = Mock()
        self.subtitle_service.list_jobs.return_value = []
        api.register_worker_routes(self.worker, lambda: self.subtitle_service)
        self.client = self.enterContext(TestClient(self.worker))
        self.finished = threading.Event()
        run = self.review._run
        def checked(plan, ids):
            try:
                run(plan, ids)
            finally:
                self.finished.set()
        self.review._run = checked

    def forward(self, endpoint, payload, timeout):
        self.assertEqual(endpoint, controller.ENDPOINT)
        response = self.client.post(endpoint, json=payload, headers={"X-API-Key": "test-only"})
        if response.status_code != 200:
            raise HTTPException(response.status_code, response.json()["detail"])
        return response.json()

    def call(self, action, plan=None, **values):
        data = dict(action=action, worker_id=self.device)
        if plan:
            data.update(token=plan["token"], approval=plan.get("approval"))
        return controller.request(self.post, self.compute, {**data, **values})

    def run_review(self, plan=None):
        self.finished.clear()
        preview = plan or self.call("preview")
        start = self.call("start", preview, confirmed=True)
        self.assertTrue(self.finished.wait(15))
        return self.call("status", start)

    def idle(self, **overrides):
        self.finished.clear()
        node = dict(advertisement(), online=True, worker_id=self.device, **self.runtime.snapshot(),
                    transcode_jobs={"active": 0}, jobs={"active": 0},
                    publication_pending=len(transcode.historical_publications()))
        with patch.object(self.compute, "status", return_value={**node, **overrides}):
            result = controller.idle_review(self.post, self.compute, self.device)
        if result:
            self.assertTrue(self.finished.wait(5))
            return self.call("status", result)

    def reload(self):
        transcode.transcode_jobs.clear()
        transcode.transcode_jobs.update(self.store.restore())
        return len(transcode.historical_publications())

    def job(self, index=0, *, stable=False, missing=False, failed=False, link="independent", wrong_digest=False):
        key, av = f"job-{index}", f"AAA-{index:03}"
        path = self.media / (av+".mkv")
        content = ("test bytes "+str(index)).encode()
        digest = hashlib.sha256(b"different" if wrong_digest else content).hexdigest()
        if missing:
            publication = dict(device=1, inode=1, size=len(content), mtime_ns=100)
        else:
            path.write_bytes(content)
            publication = file_identity(path)
            if not stable:
                publication["inode"] += 17
        task_id = f"legacy-{index}"
        if link == "linked":
            task = self.post.create_task(av_id=av, task_type="transcode", status="completed",
                                         data=dict(worker_id=self.device, worker_job_id=key,
                                                   worker_done=dict(job_id=key, output_sha256=digest)))
            task_id = task["id"]
        if link != "independent":
            self.post.add_version(av_id=av, path=str(path), status="active", file_size=len(content),
                                  source_type="transcode", metadata=dict(task_id=task_id, output_sha256=digest))
        return dict(id=key, worker_id=self.device, task_id=task_id, av_id=av, output_path=str(path),
                    temporary_path=str(path)+".part", status="failed" if failed else "worker_done",
                    output_sha256=digest, publication=publication, target_codec="av1", created_at=1, finished_at=2)

    def restore(self, *jobs):
        with closing(self.store.connect()) as db, db:
            db.executemany("INSERT INTO jobs VALUES (?,?)", [(j["id"], json.dumps(_receipt(j))) for j in jobs])
        transcode.transcode_jobs.update(self.store.restore())

    def test_legacy_61_receipts_batch_resolves_only_the_28_exact_matches(self):
        jobs = [self.job(i, stable=i>=32, missing=28<=i<32, failed=i>=58,
                         link="linked" if i<24 or 28<=i<32 else "version" if i == 24 else "independent")
                for i in range(61)]
        self.restore(*jobs)
        snapshots = {p:file_identity(p) for p in self.media.iterdir()}
        folder = self.post.db_file.parent
        with closing(sqlite3.connect(folder / "scan_cache.sqlite3")) as db, db:
            db.execute("CREATE TABLE duplicate_scan_files(path,name,size_bytes,mtime_ns,missing)")
            for path, info in snapshots.items():
                db.execute("INSERT INTO duplicate_scan_files VALUES(?,?,?,?,0)",
                           (str(path), path.name, info["size"], info["mtime_ns"]))
        with closing(sqlite3.connect(folder / "movie_dedupe.sqlite3")) as db, db:
            db.execute("CREATE TABLE moves(id,source,target)")
            db.execute("INSERT INTO moves VALUES (1,?,?)", (jobs[28]["output_path"], "trash/old.mkv"))
        with closing(sqlite3.connect(generations(self.post.db_file)[0])) as db, db:
            db.execute("CREATE TABLE postprocess_tasks(id,av_id,data_json)")
            db.execute("INSERT INTO postprocess_tasks VALUES(?,?,?)",
                       (jobs[24]["task_id"],jobs[24]["av_id"],json.dumps(dict(
                           worker_id=self.device,worker_job_id=jobs[24]["id"],
                           worker_done=dict(output_sha256=jobs[24]["output_sha256"])))))
        original_tasks = self.post.list_tasks(limit=None)
        original_versions = self.post.list_versions()
        with patch.object(worker, "output_digest", side_effect=AssertionError("preview must not hash")):
            plan = self.call("preview")
        self.assertEqual((len(plan["rows"]), plan["total"]), (32,28))
        eligible = [r["link"] for r in plan["rows"] if r["eligible"]]
        self.assertEqual([eligible.count(x) for x in ("linked","version","independent")], [24,1,3])
        records = {r["job_id"]:r for r in plan["rows"]}
        self.assertIn("快照", " ".join(records["job-24"]["hints"]))
        self.assertIn("扫描索引", " ".join(records["job-0"]["hints"]))
        self.assertIn("trash/old.mkv", " ".join(records["job-28"]["hints"]))
        self.assertIn("仍登记为有效版本", " ".join(records["job-28"]["hints"]))
        result = self.run_review(plan)
        self.assertEqual((result["state"], result["done"]), ("done",28))
        self.assertEqual(sum(r["result"]=="verified" for r in result["rows"]),28)
        restored = self.store.restore()
        self.assertEqual(sum(bool(j.get("publication_recheck")) for j in restored.values()),4)
        self.assertEqual(sum(j["status"]=="worker_done" for j in restored.values()),54)
        self.assertEqual(len(restored),61)
        self.assertEqual(self.post.list_tasks(limit=None),original_tasks)
        self.assertEqual(self.post.list_versions(),original_versions)
        with closing(self.store.connect()) as db:
            audit = db.execute("SELECT job_id,original,current FROM publication_reviews").fetchall()
            self.assertEqual(len(audit),28)
            for key, before, now in audit:
                self.assertEqual(json.loads(before), _receipt(jobs[int(key.split("-")[-1])]))
                self.assertEqual(json.loads(now), restored[key]["publication"])
        self.assertEqual(snapshots,{p:file_identity(p) for p in self.media.iterdir()})
        self.assertEqual(len(self.call("preview")["rows"]),4)

    def test_wrong_digest_wrong_device_multiple_links_or_unavailable_share_never_rebind(self):
        first, other, shared, absent = self.job(wrong_digest=True), self.job(1), self.job(2), self.job(3,missing=True)
        other["worker_id"] = "changed"
        os.link(shared["output_path"], self.media / "hardlink.mkv")
        self.restore(first, other, shared, absent)
        plan = self.call("preview")
        self.assertEqual([r["result"] for r in plan["rows"]], ["ready","conflict","changed","missing"])
        result = self.run_review(plan)
        self.assertEqual(result["rows"][0]["result"],"mismatch")
        self.assertTrue(all(j.get("publication_recheck") for j in self.store.restore().values()))
        self.roots.return_value = (self.root / "unrelated",)
        self.assertEqual(self.call("preview")["rows"][0]["result"],"mapping")
        self.roots.return_value = (self.media,)
        with patch.object(Path, "stat", side_effect=PermissionError):
            offline = worker._probe(absent, self.device, (self.media,))
        self.assertEqual(offline, ("offline",None))

    def test_confirmation_token_authentication_and_device_are_mandatory(self):
        self.restore(self.job())
        self.assertIn(self.client.post(controller.ENDPOINT, json={"action":"preview"}).status_code,(401,403))
        plan = self.call("preview")
        for payload in ({}, {"confirmed":True,"token":"old"}, {"confirmed":True,"worker_id":"other"},
                        {"confirmed":True,"approval":"other"}):
            with self.assertRaises(HTTPException):
                self.call("start", plan, **payload)
        self.runtime.set_enabled(False)
        with self.assertRaises(HTTPException):
            self.call("start", plan, confirmed=True)
        paused = self.call("preview")
        self.assertTrue(paused["paused"])
        self.runtime.set_enabled(True)
        with self.assertRaises(HTTPException):
            self.call("start", paused, confirmed=True)
        self.assertFalse(self.finished.is_set())

    def test_pausing_during_digest_stops_the_batch_without_recording_matches(self):
        self.restore(self.job(), self.job(1))
        digest = worker.output_digest
        def pause(path, *args, **kwargs):
            value = digest(path, *args, **kwargs)
            self.runtime.set_enabled(False)
            return value
        with patch.object(worker, "output_digest", side_effect=pause):
            result = self.run_review()
        self.assertEqual((result["state"],result["done"]), ("stopped",0))
        self.assertTrue(all(j.get("publication_recheck") for j in self.store.restore().values()))

    def test_changed_version_after_preview_invalidates_authorization(self):
        job = self.job(link="linked")
        self.restore(job)
        plan = self.call("preview")
        self.post.update_task(job["task_id"], status="running")
        with self.assertRaises(HTTPException):
            self.call("start", plan, confirmed=True)
        self.assertFalse(self.call("preview")["rows"][0]["eligible"])

    def test_cancel_during_read_stops_queued_items_without_a_second_batch(self):
        self.restore(self.job(), self.job(1))
        entered = threading.Event()
        proceed = threading.Event()
        def block(path, cancelled, **kwargs):
            entered.set()
            if not proceed.wait(10) or cancelled():
                raise ValueError("cancelled")
            return "unreachable"
        with patch.object(worker, "output_digest", side_effect=block) as digest:
            plan = self.call("preview")
            self.call("start", plan, confirmed=True)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.call("preview")["token"], plan["token"])
                self.assertEqual(self.review.activity()["total"], 2)
                with self.assertRaises(HTTPException):
                    self.call("start", plan, confirmed=True)
                self.call("cancel", plan)
            finally:
                proceed.set()
                self.assertTrue(self.finished.wait(5))
            self.assertEqual(digest.call_count, 1)
        self.assertEqual(self.call("status", plan)["state"], "stopped")
        self.assertTrue(all(j.get("publication_recheck") for j in self.store.restore().values()))
        self.assertIsNone(self.idle())
        self.assertEqual(self.reload(), 2)
        self.assertEqual(self.run_review()["done"], 2)
        self.assertEqual(self.reload(), 0)

    def test_expired_preview_busy_output_or_new_file_at_original_path(self):
        job = self.job()
        self.restore(job)
        plan = self.call("preview")
        self.review.plan["expires"] = 0
        with self.assertRaises(HTTPException):
            self.call("start", plan, confirmed=True)
        transcode._executing.add(job["id"])
        self.assertEqual(self.call("preview")["rows"][0]["result"], "conflict")
        transcode._executing.clear()
        plan = self.call("preview")
        Path(job["output_path"]).write_bytes(b"changed bytes")
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            result = self.run_review(plan)
        self.assertEqual(result["rows"][0]["result"], "changed")
        self.assertTrue(self.store.restore()[job["id"]]["publication_recheck"])

    def test_explicit_paused_check_skips_work_copy_does_not_resume_or_clean(self):
        self.runtime.set_enabled(False)
        initial = self.runtime.snapshot()
        jobs = [self.job(i, link="linked") for i in range(3)]
        self.restore(*jobs)
        before = {p: file_identity(p) for p in self.media.iterdir()}
        plan = self.call("preview")
        self.assertTrue(plan["extended"] and plan["paused"])
        for args in ({}, {"confirmed": True}, {"confirmed": True, "allow_paused": 1}):
            with self.assertRaises(HTTPException):
                self.call("start", plan, **args)
        with patch.object(self.runtime, "set_enabled", side_effect=AssertionError), \
                patch.object(transcode, "publish_output", side_effect=AssertionError):
            result = self.call("start", plan, allow_paused=True, confirmed=True, ids=["job-0", "job-2"])
            self.assertTrue(self.finished.wait(5))
        self.assertEqual([r["result"] for r in self.call("status", result)["rows"]],
                         ["verified", "excluded", "verified"])
        self.assertEqual(self.runtime.snapshot(), initial)
        self.assertEqual(self.reload(), 1)
        self.assertEqual(before, {p: file_identity(p) for p in self.media.iterdir()})
        self.assertEqual(len(self.post.list_versions()), 3)
        self.assertEqual({call.args[0] for call in self.compute.post.call_args_list}, {controller.ENDPOINT})

    def test_resuming_during_separately_authorized_check_stops_without_write(self):
        self.runtime.set_enabled(False)
        self.restore(self.job())
        plan = self.call("preview")
        digest = worker.output_digest
        def resume(path, *args, **kwargs):
            value = digest(path, *args, **kwargs)
            self.runtime.set_enabled(True)
            return value
        with patch.object(worker, "output_digest", side_effect=resume):
            self.call("start", plan, allow_paused=True, confirmed=True)
            self.assertTrue(self.finished.wait(5))
        self.assertEqual(self.call("status", plan)["state"], "stopped")
        self.assertEqual(self.reload(), 1)

    def test_batch_archive_missing_active_then_restart_restore_and_check(self):
        self.runtime.set_enabled(False)
        self.restore(self.job(0, link="linked", missing=True), self.job(1), self.job(2, link="version"))
        tasks, versions = self.post.list_tasks(), self.post.list_versions()
        plan = self.call("preview")
        self.assertTrue(plan["rows"][0]["active_missing"])
        for ids in (None, [], ["job-0", "job-0"], ["bad-id"], "job-0"):
            with self.assertRaises(HTTPException):
                self.call("archive", plan, ids=ids, confirmed=True)
        with self.assertRaises(HTTPException):
            self.call("archive", plan, ids=["job-0"])
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            archived = self.call("archive", plan, ids=["job-0", "job-1"], confirmed=True)
            self.assertNotEqual(archived["token"], plan["token"])
            self.assertEqual(self.reload(), 1)
            rows = {r["job_id"]:r for r in self.call("preview")["rows"]}
            self.assertTrue(rows["job-0"]["active_missing"] and rows["job-0"]["archived"])
            self.assertEqual(rows["job-1"]["archive_reason"], "manual")
            self.assertFalse(rows["job-1"]["eligible"])
            with self.assertRaises(HTTPException):
                self.call("restore", archived, ids=["job-0"], confirmed=True)
            fresh = self.call("preview")
            restored = self.call("restore", fresh, ids=["job-0", "job-1"], confirmed=True)
            self.assertEqual(self.reload(), 3)
            self.assertFalse(any(r["archived"] for r in restored["rows"]))
        self.assertEqual(self.post.list_tasks(), tasks)
        self.assertEqual(self.post.list_versions(), versions)
        self.assertFalse(self.runtime.snapshot()["compute_enabled"])

    def test_archive_fails_closed_on_reappearance_or_changed_controller_evidence(self):
        first, second = self.job(0), self.job(1, missing=True, link="linked")
        self.restore(first, second)
        plan = self.call("preview")
        Path(second["output_path"]).write_bytes(b"new")
        with self.assertRaises(HTTPException):
            self.call("archive", plan, ids=["job-0", "job-1"], confirmed=True)
        self.assertEqual(self.reload(), 2)
        fresh = self.call("preview")
        self.assertFalse(fresh["rows"][1]["archivable"])
        self.post.update_task(second["task_id"], status="running")
        with self.assertRaises(HTTPException):
            self.call("archive", fresh, ids=["job-0"], confirmed=True)
        self.assertFalse(transcode.historical_publications(archived=True))

    def test_auto_review_ignores_paused_busy_old_node_manual_preview_and_offline(self):
        self.restore(self.job(0), self.job(1, missing=True))
        self.runtime.set_enabled(False)
        self.assertIsNone(self.idle())
        self.runtime.set_enabled(True)
        for fields in (dict(online=False), dict(worker_id="another"), dict(compute_enabled=None),
                       dict(jobs={"active":1}), dict(transcode_jobs={"active":1}), dict(jobs={}),
                       dict(capabilities=["history_review"]), dict(history_review={"total":1})):
            self.assertIsNone(self.idle(**fields))
        self.assertFalse(self.compute.post.called)
        self.subtitle_service.list_jobs.return_value = [Mock(status="translation_queued")]
        self.assertIsNone(self.idle())
        self.subtitle_service.list_jobs.return_value = []
        manual = self.call("preview")
        self.assertIsNone(self.idle())
        self.assertEqual(self.call("status", manual)["state"], "preview")
        self.review.plan["expires"] = 0
        result = self.idle()
        self.assertTrue(result["automatic"])
        self.assertEqual([r["result"] for r in result["rows"]], ["verified", "missing"])
        self.assertEqual(self.reload(), 1)
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            self.assertIsNone(self.idle())

    def test_auto_digest_mismatch_is_not_repeated_or_archived_after_restart(self):
        self.restore(self.job(0, wrong_digest=True), self.job(1))
        result = self.idle()
        self.assertEqual([r["result"] for r in result["rows"]], ["mismatch", "verified"])
        self.assertEqual(self.reload(), 1)
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            self.assertIsNone(self.idle())
            manual = self.call("preview")
            self.assertTrue(manual["rows"][0]["previous_mismatch"])
            self.assertFalse(manual["rows"][0]["archivable"])
            with self.assertRaises(HTTPException):
                self.call("archive", manual, confirmed=True, ids=["job-0"])
        self.assertEqual(self.run_review(manual)["rows"][0]["result"], "mismatch")

    def test_automatic_interruption_by_new_job_and_pause_never_commits(self):
        self.restore(self.job(0), self.job(1))
        digest = worker.output_digest
        def busy(path, *args, **kwargs):
            value = digest(path, *args, **kwargs)
            self.subtitle_service.list_jobs.return_value = [Mock(status="queued")]
            return value
        with patch.object(worker, "output_digest", side_effect=busy):
            self.assertEqual(self.idle()["state"], "stopped")
        self.assertEqual(self.reload(), 2)
        self.subtitle_service.list_jobs.return_value = []
        self.runtime.set_enabled(False)
        self.assertIsNone(self.idle())
        self.assertEqual(self.reload(), 2)

    def test_automatic_relocation_can_repeat_only_after_another_identity_change(self):
        job = self.job(0)
        self.restore(job)
        self.idle()
        self.assertEqual(self.reload(), 0)
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            self.assertIsNone(self.idle())
        path = Path(job["output_path"])
        old = file_identity(path)
        temp = path.with_suffix(".new")
        temp.write_bytes(path.read_bytes())
        os.utime(temp, ns=(path.stat().st_atime_ns,old["mtime_ns"]))
        os.replace(temp,path)
        self.assertNotEqual(old["inode"], file_identity(path)["inode"])
        self.assertEqual(self.reload(), 1)
        self.assertEqual(self.idle()["rows"][0]["result"], "verified")
        self.assertEqual(self.reload(), 0)

    def test_older_worker_can_still_verify_but_cannot_archive_or_verify_paused(self):
        self.restore(self.job())
        node = dict(advertisement(), online=True, worker_id=self.device, compute_enabled=True)
        node["capabilities"].remove("history_review_v2")
        with patch.object(self.compute, "status", return_value=node):
            plan = self.call("preview")
            self.assertFalse(plan["extended"])
            with self.assertRaises(HTTPException):
                self.call("archive", plan, ids=["job-0"], confirmed=True)
            self.assertEqual(self.run_review(plan)["done"], 1)
            self.runtime.set_enabled(False)
            node["compute_enabled"] = False
            with self.assertRaises(HTTPException):
                self.call("start", self.call("preview"), allow_paused=True, confirmed=True)

    def test_work_copy_outside_paused_review_and_automatic_actions(self):
        self.runtime.set_enabled(False)
        pending = self.job(0)
        original = Path(pending["output_path"])
        work = self.media / "moviemuse" / "processing" / "transcode" / "mmstd-0123456789abcdef" / original.name
        work.parent.mkdir(parents=True)
        original.rename(work)
        pending.update(output_path=str(work), temporary_path=str(work)+".part")
        self.restore(pending)
        initial = file_identity(work)
        preview = self.call("preview")
        row, = preview["rows"]
        self.assertTrue(row["work_copy"])
        self.assertFalse(row["eligible"] or row["archivable"])
        with patch.object(worker, "output_digest", side_effect=AssertionError):
            for action in ("archive", "start"):
                with self.assertRaises(HTTPException):
                    self.call(action, preview, ids=["job-0"], confirmed=True, allow_paused=True)
            self.runtime.set_enabled(True)
            self.review.plan["expires"] = 0
            self.assertIsNone(self.idle())
        self.assertEqual(self.reload(), 1)
        self.assertEqual(file_identity(work), initial)
        self.assertTrue(self.call("preview")["rows"][0]["eligible"])

    def test_transient_read_failure_deferred_on_restart_but_manual_retry_allowed(self):
        self.restore(self.job(0))
        with patch.object(worker, "output_digest", side_effect=OSError("unavailable")) as digest:
            self.assertEqual(self.idle()["rows"][0]["result"], "retry")
            self.assertEqual(self.reload(), 1)
            self.assertIsNone(self.idle())
            self.assertEqual(digest.call_count, 1)
        self.assertEqual(self.run_review()["rows"][0]["result"], "verified")
        self.assertEqual(self.reload(), 0)

    def test_automatic_archive_only_with_proven_retirement_and_manual_restore_wins(self):
        jobs = [self.job(i, missing=True, link="linked") for i in range(5)]
        self.restore(*jobs)
        versions = {v["av_id"]: v for v in self.post.list_versions()}
        for i, job in enumerate(jobs):
            path = job["output_path"]
            old = versions[job["av_id"]]
            self.post.update_task(job["task_id"], output_path=path, data={"version_id":old["id"]})
            if i == 0:
                continue  # still active
            if i in (1, 2):
                self.post.update_version(old["id"], status="trashed", trashed_at=123,
                    metadata=dict(trashed_path="trash/file.mkv", trash_result=dict(
                        status="moved", source=path if i == 1 else "different", target="trash/file.mkv")))
            if i in (3, 4):
                task = self.post.create_task(av_id=job["av_id"], task_type="standard_upgrade",
                                             status="completed", source_version_id=old["id"])
                new = self.post.add_version(av_id=job["av_id"], status="active", path=path+".new",
                      source_type="standard_upgrade", metadata=dict(task_id=task["id"],
                      activated_by="standard_upgrade", previous_id=old["id"] if i == 3 else "different"))
                self.post.update_task(task["id"], data=dict(version_id=new["id"],activation={"active_version_id":new["id"]}))
                self.post.update_version(old["id"], status="superseded", path=path+".retained",
                                         metadata=dict(successor=new["id"], retained_subtitle="retained.srt"))
        before = self.post.list_versions()
        self.idle()
        self.assertEqual(self.reload(), 3)
        archived = transcode.historical_publications(archived=True)
        self.assertEqual({v["id"]:v["publication_archive_reason"] for v in archived},
                          {"job-1":"trashed", "job-3":"superseded"})
        plan = self.call("preview")
        self.call("restore", plan, ids=["job-1", "job-3"], confirmed=True)
        self.assertEqual(self.reload(), 5)
        self.review.plan["expires"] = 0
        self.idle()
        self.assertEqual(self.reload(), 5)
        self.assertEqual(self.post.list_versions(), before)

    def test_fresh_and_disabled_schedulers_do_not_touch_worker(self):
        from app.controller.subscriptions.standard_queue import StandardQueue
        from app.controller.subscriptions import resident
        services = Mock()
        services.postprocess.return_value = self.post
        with patch.dict(os.environ, MOVIEMUSE_STANDARD="1", COMPUTE_NODE_ONLY="0", MOVIEMUSE_SAFE_MODE="0",
                        MOVIEMUSE_INSTANCE_ID="local-test", MOVIEMUSE_ACCEPTANCE="0",
                        MOVIEMUSE_SUBSCRIPTION_PREVIEW="0", MOVIEMUSE_AUTO_HISTORY_REVIEW="1"), \
                patch.object(resident, "active", return_value=[]), patch.object(resident, "automatic", return_value=False):
            queue = StandardQueue(services, Mock(), self.compute, Mock(), Mock(), Mock())
            queue.run = Mock()
            queue.maintenance.tick = Mock()
            queue.tick()
            queue.next_history_review = 0
            for key, value in (("MOVIEMUSE_AUTO_HISTORY_REVIEW","0"), ("MOVIEMUSE_SAFE_MODE","1"),
                               ("MOVIEMUSE_ACCEPTANCE","1"), ("MOVIEMUSE_INSTANCE_ID","unraid-dev")):
                with patch.dict(os.environ, {key:value}):
                    queue.tick()
            queue.run.assert_not_called()
            queue.tick()
            queue.tick()
            queue.run.assert_called_once()
            self.assertEqual(queue.run.call_args.args[:2], ("history_review", controller.idle_review))
            self.compute.status.assert_not_called()

    def test_database_receipt_mutation_prevents_overwrite(self):
        job = self.job()
        self.restore(job)
        plan = self.call("preview")
        modified = dict(_receipt(job), task_id="other")
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE jobs SET receipt=?", (json.dumps(modified),))
        self.assertEqual(self.run_review(plan)["rows"][0]["result"], "retry")
        with closing(self.store.connect()) as db:
            self.assertEqual(json.loads(db.execute("SELECT receipt FROM jobs").fetchone()[0]), modified)
