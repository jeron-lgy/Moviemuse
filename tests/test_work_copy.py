"""Real disposable files for handoff and retirement. Never mount the user's data for these tests."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.controller.postprocessing import standard, work_copy
from app.controller.subscriptions import copy_maintenance as copies, trial, resident
from app.shared import transcode as worker
from app.shared.compute_protocol import advertisement
from app.shared.library_receipt import next_receipt, transferred
from app.shared.transcode_output import file_identity
from app.shared.transcode_store import TranscodeStore


class LibraryFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_INSTANCE_ID="unraid-dev", MOVIEMUSE_STANDARD="1",
                                    MOVIEMUSE_SUBSCRIPTION_PREVIEW="1", APP_DATA_DIR=str(self.root/"worker")))
        self.enterContext(patch.multiple(trial, ROOT=self.root/"trial", STATE=self.root/"trial"/"state.json"))
        self.enterContext(patch.object(standard, "ROOT", self.root/"media"))
        self.when = time.time()-86600
        video = b"synthetic independent AV1"
        self.digest = hashlib.sha256(video).hexdigest()
        self.job = job = dict(task="a"*32, hash="b"*40, av="TEST-001", run="mmdev-"+"c"*16, source="original.mp4",
                              worker="device", phase="done", resident=True, standard=True, created=self.when-80,
                              switch_at=self.when-1, product_size=len(video))
        self.slot, self.path = slot, product = standard.paths(job)
        self.caption = slot.target.with_suffix(".zh-CN.srt")
        for p in (slot.source,slot.target,product):
            p.parent.mkdir(parents=True)
        self.original = b"unique movie for seeding"
        slot.source.write_bytes(self.original)
        slot.target.write_bytes(video)
        product.write_bytes(video)
        self.caption.write_bytes(b"subtitle")
        marker = slot.target.parent/".moviemuse-owner"
        marker.write_text("f"*32,encoding="ascii")
        self.part = product.parent/".moviemuse-part.part"
        self.part.write_bytes(b"excluded part")
        self.sidecar = product.with_suffix(".vtt")
        self.sidecar.write_bytes(b"vtt")
        self.item_id = "d"*32
        job.update(size=len(self.original), record=dict(run=job["run"], hash=job["hash"], item=self.item_id,
                    path=str(slot.target), source=str(slot.source), owner="f"*32),
                   change=dict(digest=self.digest, subtitle_digest=hashlib.sha256(self.caption.read_bytes()).hexdigest()))
        resident.save(job)
        self.worker = dict(id="e"*32, task_id=job["task"], av_id=job["av"], output_path=str(product),
                           input_path=str(slot.source), temporary_path=str(self.part), target_codec="av1",
                           status="worker_done", publication=file_identity(product), output_sha256=self.digest,
                           worker_id="device", protocol_version=1)
        self.proof = dict(task_id=job["task"], job_id=self.worker["id"], run=job["run"], size=len(video),
                          item_id=self.item_id, confirmed_at=self.when, output_sha256=self.digest, worker_id="device")


class TransferTests(LibraryFixture):
    def test_no_overwrite_or_unverified_binding(self):
        for k in self.proof:
            with self.assertRaises(ValueError, msg=k):
                next_receipt(self.worker, dict(self.proof,phase="archived",**{k:"invalid"}))
        for status in ("failed", "queued", "cancelled"):
            with self.assertRaises(ValueError):
                next_receipt(dict(self.worker,status=status),dict(self.proof,phase="archived"))
        with self.assertRaises(ValueError):
            next_receipt(self.worker,dict(self.proof,phase="released"))
        with self.assertRaises(ValueError):
            next_receipt(dict(self.worker,output_path=str(self.slot.target)),dict(self.proof,phase="archived"))

    def test_verified_recheck_transfers_and_restores_without_reopening_cleaned_output(self):
        store=TranscodeStore(self.root/"db")
        old = dict(self.worker,publication=dict(self.worker["publication"], inode=0))
        store.save(old)
        failed=store.restore()[self.worker["id"]]
        self.assertTrue(failed["publication_recheck"])
        self.assertEqual(store.restore()[self.worker["id"]]["status"],"failed")
        archived = next_receipt(failed,dict(self.proof,phase="archived"))
        self.assertNotIn("publication_recheck",archived)
        self.assertTrue(transferred(archived))
        self.assertIs(archived,next_receipt(archived,dict(self.proof,phase="archived")))
        store.save(archived)
        releasing = next_receipt(store.restore()[old["id"]],dict(self.proof,phase="releasing"))
        with self.assertRaises(ValueError):
            next_receipt(releasing,dict(self.proof,phase="released"))
        self.path.unlink()
        released = next_receipt(releasing,dict(self.proof,phase="released"))
        store.save(released)
        after = store.restore()[self.worker["id"]]
        self.assertEqual((after["status"],after["library_receipt"]["phase"]),("worker_done","released"))
        self.assertTrue(self.slot.target.exists())
        store.save(dict(released,library_receipt=dict(released["library_receipt"], task_id="wrong")))
        self.assertTrue(store.restore()[old["id"]]["publication_recheck"])

    def test_worker_route_checks_presence_and_idempotence(self):
        with patch.multiple(worker, _store=None, _storage_unavailable=False, transcode_jobs={},
                            _last_checkpoint={}, _waiting={}):
            store = worker.initialize_transcode_jobs()
            store.save(self.worker)
            worker.transcode_jobs.update(store.restore())
            with self.assertRaises(HTTPException):
                worker.accept_library_receipt(self.worker["id"],dict(self.proof,phase="archived",task_id="alien"))
            for _ in range(2):
                receipt = worker.accept_library_receipt(self.worker["id"],dict(self.proof,phase="archived"))
                self.assertEqual(receipt["phase"],"archived")
            self.assertTrue(transferred(store.restore()[self.worker["id"]]))
            self.assertTrue(self.path.exists())


@unittest.skipUnless(os.name == "posix", "Uses Linux directory descriptors and flock")
class RetireTests(LibraryFixture):
    def setUp(self):
        super().setUp()
        job=self.job
        self.row = dict(id=job["av"],qb_hash=job["hash"],jellyfin_item_id=self.item_id,jellyfin_path=str(self.slot.target),
                        library_status="in_library",download_status="completed",library_confirmation_source="jellyfin",
                        library_confirmed_at=self.when)
        self.services=Mock()
        self.services.subscriptions.return_value.get_subscribed_av.return_value=[self.row]
        post=self.services.postprocess.return_value
        done=dict(self.worker,job_id=self.worker["id"])
        data=dict(worker_job_id=self.worker["id"],worker_id="device",worker_protocol=1,worker_done=done,
                  instant_play=job["record"],version_id="version",transcode_validation=dict(ok=True,codec_name="av1"))
        task=dict(id=job["task"],task_type="subscription",status="completed",data=data,output_path=str(self.path),
                  input_path=str(self.slot.source),av_id=job["av"],torrent_hash=job["hash"])
        self.task = task
        post.get_task.return_value=task
        post.get_qb_torrent.return_value=dict(task_id=job["task"],av_id=job["av"],category="moviemuse-new",tags=job["run"])
        post.library_lineage.return_value=([dict(id="version",path=str(self.slot.target),status="active",
            file_size=job["product_size"],metadata=dict(task_id=job["task"],worker_output=str(self.path),
                                                      output_sha256=self.digest))], {})
        self.compute=Mock()
        self.compute.status.return_value=dict(advertisement(), online=True, worker_id="device",
                                              compute_enabled=True, runtime_changed_at=time.time(), maintenance_resumed_at=0)
        self.compute.get.side_effect=lambda path:dict(storage=dict(history_complete=True),worker_id="device",
            total=1,jobs=[worker.public_transcode_job(self.worker)])
        self.requests=[]
        def handoff(url,payload,timeout):
            self.requests.append(payload["phase"])
            self.worker=next_receipt(self.worker,payload)
            return dict(protocol_version=1,worker_id="device",receipt=self.worker["library_receipt"])
        self.compute.post.side_effect=handoff
        self.external=self.enterContext(patch.object(copies,"_external"))
        self.controller=copies.Copies(self.services,Mock(),self.compute)
        self.policy=copies.policy()

    def inspect(self):
        return self.controller.inspect(self.job,self.row,self.policy,copies.worker_inventory(self.compute))

    def intact(self):
        self.assertEqual(self.slot.source.read_bytes(), self.original)
        self.assertEqual(hashlib.sha256(self.slot.target.read_bytes()).hexdigest(), self.digest)
        self.assertEqual(self.caption.read_bytes(),b"subtitle")
        self.assertEqual(self.sidecar.read_bytes(),b"vtt")
        self.assertEqual(self.part.read_bytes(),b"excluded part")

    def test_dry_run_then_clean_only_selected_video(self):
        item=self.inspect()
        self.assertEqual((item["action"],item["parts"],item["captions"]),("cleanup",1,1))
        self.assertEqual(self.requests,[])
        self.assertFalse(copies.storage().exists())
        self.assertTrue(self.path.exists())
        self.controller.apply(item,self.policy,"cleanup")
        self.assertEqual(self.requests,["archived","releasing","released"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.inspect()["action"],"released")
        self.intact()
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"cleanup")

    def test_pause_or_lost_device_after_preview_blocks_cleanup_and_even_archive(self):
        from app.controller.subscriptions.maintenance import summary
        item = self.inspect()
        machine = self.compute.status.return_value
        machine.update(compute_enabled=False)
        machine["capabilities"].remove("library_handoff")
        self.external.reset_mock()
        paused = self.inspect()
        self.assertEqual(paused["action"], "paused")
        self.assertFalse(paused["automatic"] or paused["can_archive"])
        counts = summary([], [paused])
        self.assertEqual((counts["paused_due"], counts["due_bytes"]), (1, 0))
        for action in ("archive", "cleanup"):
            with self.assertRaises(ValueError):
                self.controller.apply(item, self.policy, action)
        self.external.assert_not_called()
        machine.update(advertisement())
        for changed in (dict(compute_enabled=None), dict(compute_enabled=True, online=False),
                        dict(online=True, worker_id="other"), dict(worker_id="device", runtime_changed_at=time.time()+1)):
            machine.update(changed)
            with self.assertRaises(ValueError):
                self.controller.apply(item, self.policy, "cleanup")
        self.assertEqual(self.requests, [])
        self.assertTrue(self.path.exists())
        self.intact()

    def test_expiry_during_pause_is_never_automatically_caught_up_after_resume_or_restart(self):
        from app.controller.subscriptions.maintenance import Maintenance, summary
        queue = Mock(services=self.services, compute=self.compute, reload_pending=False, draining=False)
        self.row["library_confirmed_at"] = time.time() - 3600
        self.policy = copies.configure(self.policy, 24, True, [self.inspect()])
        machine = self.compute.status.return_value
        self.compute.reset_mock()
        expiry = self.row["library_confirmed_at"] + 86400
        with patch.object(time, "time", return_value=expiry + 10):
            for enabled, resumed in ((False, 0), (True, None), (True, expiry), (True, expiry+1)):
                machine.update(compute_enabled=enabled, runtime_changed_at=expiry+2, maintenance_resumed_at=resumed)
                Maintenance(queue)._automatic(self.policy, expiry + 10)
                self.assertEqual(self.requests, [])
                self.compute.get.assert_not_called()
            item = self.inspect()
            self.assertTrue(item["backlog"])
            self.assertEqual(summary([], [item])["backlog"], 1)
            with self.assertRaises(ValueError):
                self.controller.apply(item, self.policy, "cleanup", automatic=True)
            self.assertTrue(self.path.exists())
            self.controller.apply(item, self.policy, "cleanup")
        self.assertEqual(self.requests, ["archived", "releasing", "released"])
        self.intact()

    def test_pause_after_staging_keeps_recoverable_copy_until_new_confirmation(self):
        write = resident.write
        machine = self.compute.status.return_value
        def pause_at_staged(path, record):
            write(path, record)
            if record.get("phase") == "staged":
                machine.update(compute_enabled=False)
        with patch.object(resident, "write", side_effect=pause_at_staged), self.assertRaises(ValueError):
            self.controller.apply(self.inspect(), self.policy, "cleanup")
        journal = copies.journal_for(self.job)
        self.assertEqual(journal["phase"], "staged")
        staged = self.path.with_name(work_copy._hidden(journal))
        self.assertEqual(hashlib.sha256(staged.read_bytes()).hexdigest(), self.digest)
        self.assertEqual(self.requests, ["archived", "releasing"])
        self.assertEqual(self.inspect()["action"], "paused")
        machine.update(compute_enabled=True, runtime_changed_at=time.time()+1, maintenance_resumed_at=time.time())
        item = self.inspect()
        self.assertTrue(item["backlog"])
        self.controller.apply(item, self.policy, "cleanup")
        self.assertEqual(self.requests[-1], "released")
        self.intact()

    def test_future_only_and_archive_without_deletion(self):
        self.row["library_confirmed_at"]=time.time()-100
        self.worker.update(status="failed", error_code="worker_output_unconfirmed",publication_recheck=True)
        item=self.inspect()
        self.assertTrue(item["recheck"] and item["verified"])
        self.assertEqual(item["action"],"archive")
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"cleanup")
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"archive",automatic=True)
        self.controller.apply(item,self.policy,"archive")
        self.assertEqual(self.requests,["archived"])
        self.assertTrue(self.path.exists())
        self.assertEqual(self.inspect()["action"],"retain")
        self.intact()

    def test_multiple_links_never_delete(self):
        second=self.root/"foreign"
        os.link(self.path,second)
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertTrue(second.exists() and self.path.exists())
        self.intact()

    def test_expired_work_may_be_archived_without_granting_deletion(self):
        item = self.inspect()
        self.assertTrue(item["can_archive"] and item["due"])
        self.controller.apply(item, self.policy, "archive")
        self.assertEqual(self.requests, ["archived"])
        self.assertTrue(self.path.exists())
        self.assertFalse(self.inspect()["can_archive"])
        self.intact()

    def test_scope_for_old_jobs_is_individual_and_not_portable_to_another_file(self):
        due = self.inspect()
        with self.assertRaises(ValueError):
            copies.configure(self.policy,24,True,[due])
        self.row["library_confirmed_at"]=time.time()-100
        candidate = self.inspect()
        with self.assertRaises(ValueError):
            copies.configure(self.policy,0,True,[candidate])
        self.policy = copies.configure(self.policy,24,True,[candidate])
        approved = self.inspect()
        self.assertTrue(approved["automatic"])
        self.controller.apply(approved,self.policy,"archive",automatic=True)
        self.assertTrue(self.inspect()["automatic"])
        os.utime(self.path, (time.time(),time.time()+1))
        self.assertFalse(self.inspect()["automatic"])
        self.policy = copies.configure(self.policy,24,False)
        self.assertEqual(self.policy["included"],{})
        self.assertTrue(self.path.exists())
        self.intact()

    def test_authorized_existing_copy_is_not_touched_before_its_day_is_up(self):
        from app.controller.subscriptions.maintenance import Maintenance
        queue = Mock(services=self.services, compute=self.compute, reload_pending=False, draining=False)
        maintenance = Maintenance(queue)
        self.row["library_confirmed_at"] = time.time() - 3600
        self.policy = copies.configure(self.policy,24,True,[self.inspect()])
        self.compute.reset_mock()
        expiry = self.row["library_confirmed_at"] + 86400
        maintenance._automatic(self.policy, expiry - 1)
        self.compute.get.assert_not_called()
        self.assertEqual(self.requests, [])
        self.assertTrue(self.path.exists())
        with patch.object(time,"time",return_value=expiry):
            maintenance._automatic(self.policy,expiry)
        self.assertEqual(self.requests, ["archived","releasing","released"])
        self.assertFalse(self.path.exists())
        self.intact()

    def test_preview_cache_never_replaces_approved_content_check(self):
        with patch.object(standard, "output_digest", wraps=standard.output_digest) as digest:
            item = self.inspect()
            self.inspect()
            self.assertEqual(sum(a.args[0] == self.path for a in digest.call_args_list), 1)
            self.controller.apply(item,self.policy,"cleanup")
            self.assertEqual(sum(a.args[0] == self.path for a in digest.call_args_list), 2)
        self.intact()

    def test_file_change_between_previews_invalidates_cache(self):
        self.inspect()
        previous = self.slot.target.lstat()
        self.slot.target.write_bytes(b"w"*previous.st_size)
        os.utime(self.slot.target,ns=(previous.st_atime_ns,previous.st_mtime_ns))
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertEqual(self.requests,[])
        self.assertTrue(self.path.exists())

    def test_symlink_target_refused(self):
        self.path.unlink()
        self.path.symlink_to(self.slot.target)
        with self.assertRaises(ValueError):
            self.inspect()
        self.intact()

    def test_file_replacement_or_changed_playback_blocks_cleanup(self):
        item=self.inspect()
        old=self.path.stat()
        self.path.write_bytes(b"z"*old.st_size)
        os.utime(self.path, ns=(old.st_atime_ns,old.st_mtime_ns))
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"cleanup")
        self.assertEqual(self.requests,[])
        self.assertTrue(self.path.exists())
        self.intact()

    def test_externally_changed_bindings_block_execution(self):
        item=self.inspect()
        self.row["qb_hash"]="different"
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"cleanup")
        self.row["qb_hash"]=self.job["hash"]
        self.external.side_effect=ValueError("Jellyfin missing")
        with self.assertRaises(ValueError):
            self.controller.apply(item,self.policy,"cleanup")
        self.assertEqual(self.requests,[])
        self.assertTrue(self.path.exists())
        self.intact()

    def test_restart_after_retirement_before_worker_ack(self):
        original=self.compute.post.side_effect
        def disconnect(url,payload,timeout):
            if payload["phase"] == "released":
                raise OSError("worker offline")
            return original(url,payload,timeout)
        self.compute.post.side_effect=disconnect
        with self.assertRaises(OSError):
            self.controller.apply(self.inspect(),self.policy,"cleanup")
        self.assertFalse(self.path.exists())
        self.assertEqual(copies.journal_for(self.job)["phase"],"staged")
        self.compute.post.side_effect=original
        self.controller.apply(self.inspect(),self.policy,"cleanup")
        self.assertEqual(copies.journal_for(self.job)["phase"],"released")
        self.intact()

    def test_crash_after_staging_resumes_exact_inode(self):
        original=work_copy._move_exclusive
        def interrupted(*args):
            original(*args)
            raise OSError("restart")
        with patch.object(work_copy,"_move_exclusive",side_effect=interrupted), self.assertRaises(OSError):
            self.controller.apply(self.inspect(),self.policy,"cleanup")
        self.assertFalse(self.path.exists())
        self.assertEqual(copies.journal_for(self.job)["phase"],"releasing")
        self.controller.apply(self.inspect(), self.policy,"cleanup")
        self.assertEqual(self.inspect()["action"],"released")
        self.intact()

    def _interrupt_link_stage(self):
        original = os.link
        def disconnect(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("disconnect after creating the second name")
        with patch.object(work_copy, "_try_rename", return_value=False), \
             patch.object(os, "link", side_effect=disconnect), self.assertRaises(OSError):
            self.controller.apply(self.inspect(), self.policy, "cleanup")
        journal = copies.journal_for(self.job)
        self.assertEqual(journal["phase"], "releasing")
        self.assertIs(journal["link_stage"], True)
        hidden = self.path.with_name(work_copy._hidden(journal))
        self.assertTrue(hidden.samefile(self.path))
        self.assertEqual(self.path.lstat().st_nlink, 2)
        return hidden

    def test_shfs_resume_after_link_before_unlink(self):
        hidden = self._interrupt_link_stage()
        self.controller = copies.Copies(self.services, Mock(), self.compute)
        self.controller.apply(self.inspect(), self.policy, "cleanup")
        self.assertEqual(self.requests, ["archived", "releasing", "released"])
        self.assertFalse(self.path.exists() or hidden.exists())
        self.assertEqual(set(self.path.parent.iterdir()), {self.sidecar, self.part})
        self.intact()

    def test_shfs_pair_must_not_have_a_third_name(self):
        hidden = self._interrupt_link_stage()
        foreign = self.path.with_name("other.mp4")
        os.link(self.path, foreign)
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertTrue(hidden.samefile(foreign) and self.path.samefile(foreign))
        self.assertEqual(self.requests, ["archived", "releasing"])
        self.intact()

    def test_shfs_pair_with_substituted_file_cannot_resume(self):
        hidden = self._interrupt_link_stage()
        self.path.unlink()
        self.path.write_bytes(hidden.read_bytes())
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertTrue(self.path.is_file() and hidden.is_file())
        self.assertFalse(hidden.samefile(self.path))
        self.intact()

    def test_shfs_staging_name_collision_does_not_overwrite(self):
        def collide(fd, source, target):
            self.path.with_name(target).write_bytes(b"not a work video")
            return False
        with patch.object(work_copy, "_try_rename", side_effect=collide), self.assertRaises(ValueError):
            self.controller.apply(self.inspect(), self.policy, "cleanup")
        hidden = self.path.with_name(work_copy._hidden(copies.journal_for(self.job)))
        self.assertEqual(hidden.read_bytes(), b"not a work video")
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), self.digest)
        self.intact()

    def test_rename_permission_error_must_not_use_link_fallback(self):
        lib = Mock()
        lib.renameat2.return_value = -1
        with patch.object(work_copy.ctypes, "CDLL", return_value=lib), \
             patch.object(work_copy.ctypes, "get_errno", return_value=errno.EACCES), \
             patch.object(os, "link") as linking, self.assertRaises(PermissionError):
            self.controller.apply(self.inspect(), self.policy, "cleanup")
        linking.assert_not_called()
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), self.digest)
        self.intact()
