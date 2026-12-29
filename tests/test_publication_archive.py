"""Worker receipt visibility. Only temporary files and an isolated local database."""
import hashlib
import json
import os
import sqlite3
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import HTTPException

from app.shared import publication_archive, transcode
from app.shared.av1_validation import DecodeVerifier
from app.shared.runtime import worker_id
from app.shared.transcode_output import file_identity


class PublicationArchiveTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media = root / "outputs"
        self.media.mkdir()
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(root / "worker"), MEDIA_DIRS=str(self.media),
                                     COMPUTE_ALLOWED_MEDIA_DIRS=str(self.media)))
        self.enterContext(patch.multiple(transcode, _store=None, transcode_jobs={}, _storage_unavailable=False,
                                         _executing=set(), _waiting={}, _transcode_processes={}, _last_checkpoint={}))
        self.device = worker_id()
        self.store = transcode.initialize_transcode_jobs()
        self.first = self.media / "output.mkv"
        self.first.write_bytes(b"original")
        self.missing = self.media / "missing.mkv"
        original = file_identity(self.first)
        # Reserve another real file ID, so a subsequent replacement can never
        # accidentally receive the synthetic receipt's ID on sequential filesystems.
        reserved = self.media / "reserved"
        reserved.write_bytes(b"placeholder")
        original["inode"] = reserved.stat().st_ino
        self.receipt = dict(id="a", task_id="t1", output_path=str(self.first), worker_id=self.device,
                            status="worker_done", publication=original, output_sha256=hashlib.sha256(b"original").hexdigest())
        self.store.save(self.receipt)
        self.store.save(dict(self.receipt, id="b", task_id="t2", output_path=str(self.missing)))
        self.store.save(dict(self.receipt, id="c", task_id="t3", status="failed", output_path=str(self.media/"other"),
                             error_code="worker_output_unconfirmed"))
        self.restart()

    def restart(self):
        transcode._store = None
        self.store = transcode.initialize_transcode_jobs()

    def check_counts(self, pending, archived):
        state = transcode.transcode_storage_report()
        self.assertEqual((state["publication_pending"], state["publication_archived"]), (pending, archived))
        self.assertEqual(len(transcode.historical_publications()), pending)
        self.assertEqual(len(transcode.historical_publications(archived=True)), archived)

    def receipts(self):
        with closing(self.store.connect()) as db:
            return dict(db.execute("SELECT id,receipt FROM jobs"))

    def test_reversible_after_restart_preserves_original_receipts_and_archive_audit(self):
        before = self.receipts()
        original = file_identity(self.first)
        self.check_counts(2, 0)
        selected = transcode.historical_publications()
        stamps = {"a": DecodeVerifier.stamp(self.first), "b": None}
        self.assertEqual(transcode.set_historical_archive(selected, True, "manual", expected_stamps=stamps), 2)
        self.check_counts(0, 2)
        self.restart()
        self.check_counts(0, 2)
        archived = transcode.historical_publications(archived=True)
        for item in archived:
            self.assertTrue(item["publication_archived"])
            self.assertEqual(item["publication_archive_reason"], "manual")
            self.assertGreater(item["publication_archived_at"], 0)
            self.assertEqual(item["status"], "failed")
            self.assertTrue(item["publication_recheck"])
        self.assertNotIn("publication_archived", transcode.transcode_job_snapshot("c"))
        with closing(sqlite3.connect(self.store.backup)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM publication_archives WHERE closed_at IS NULL").fetchone(), (2,))
        with patch.object(publication_archive, "observe", side_effect=AssertionError("undo needs no file access")):
            self.assertEqual(transcode.set_historical_archive(archived, False, "restored"), 2)
        self.restart()
        self.check_counts(2, 0)
        restored = transcode.historical_publications()
        self.assertTrue(all(j["publication_restored"] for j in restored))
        with self.assertRaises(ValueError):
            transcode.set_historical_archive(restored, True, "superseded")
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT reason,closed_reason FROM publication_archives").fetchall(),
                             [("manual", "restored")] * 2)
        transcode.set_historical_archive(restored, True, "manual")
        self.restart()
        self.assertNotIn("publication_restored", transcode.transcode_job_snapshot("b"))
        self.assertEqual(self.receipts(), before)
        self.assertEqual(original, file_identity(self.first))
        self.assertFalse(self.missing.exists())

    def test_atomic_rollback_for_last_row_change_or_database_error(self):
        pending = transcode.historical_publications()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE jobs SET receipt=? WHERE id=?",
                       (json.dumps(dict(pending[-1], status="worker_done", task_id="different")), pending[-1]["id"]))
        with self.assertRaises(ValueError):
            transcode.set_historical_archive(pending, True, "manual")
        with closing(self.store.connect()) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM publication_archives").fetchone(), (0,))
            db.execute("""CREATE TRIGGER block_write BEFORE INSERT ON publication_archives
                          WHEN NEW.job_id='a' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            transcode.set_historical_archive([pending[0]], True, "manual")
        self.check_counts(2, 0)

    def test_cannot_use_archived_preview_to_confirm_or_archive_again(self):
        previous = transcode.transcode_job_snapshot("a")
        transcode.set_historical_archive([previous], True, "manual")
        current = transcode.transcode_job_snapshot("a")
        for job in (previous, current):
            with self.assertRaises(ValueError):
                transcode.set_historical_archive([job], True, "manual")
            with self.assertRaises(ValueError):
                transcode.confirm_historical_publication(job, DecodeVerifier.stamp(self.first), job["output_sha256"])
            with self.assertRaises(ValueError):
                self.store.rebind_historical_publication(job, file_identity(self.first))
        self.restart()
        self.check_counts(1, 1)
        transcode.set_historical_archive([current], False, "restored")
        active = transcode.transcode_job_snapshot("a")
        transcode.confirm_historical_publication(active, DecodeVerifier.stamp(self.first), active["output_sha256"])
        self.restart()
        self.check_counts(1, 0)
        self.assertEqual(transcode.transcode_job_snapshot("a")["status"], "worker_done")

    def test_archive_is_scoped_to_the_exact_visible_file_and_receipt(self):
        selected = transcode.historical_publications()
        expected = {"a": DecodeVerifier.stamp(self.first), "b": None}
        self.missing.write_bytes(b"appeared")
        with self.assertRaises(ValueError):
            transcode.set_historical_archive(selected, True, "manual", expected_stamps=expected)
        self.missing.unlink()
        transcode.set_historical_archive(selected, True, "manual", expected_stamps=expected)
        self.missing.write_bytes(b"appeared")
        other = self.media / "replacement"
        other.write_bytes(b"modified")
        os.utime(other, ns=(expected["a"][3], expected["a"][3]))
        os.replace(other, self.first)
        self.restart()
        self.check_counts(2, 0)
        self.missing.unlink()
        self.restart()
        self.check_counts(2, 0)
        self.assertEqual(self.first.read_bytes(), b"modified")

    def test_new_receipt_same_job_id_and_eviction_never_inherit_an_old_archive(self):
        transcode.set_historical_archive([transcode.transcode_job_snapshot("a")], True, "manual")
        transcode.set_historical_archive([transcode.transcode_job_snapshot("b")], True, "trashed")
        self.store.save(dict(self.receipt, task_id="replacement"), removed={"b"})
        self.store.save(dict(self.receipt, id="b", task_id="t2", output_path=str(self.missing)))
        self.restart()
        self.check_counts(2, 0)
        with closing(self.store.connect()) as db:
            self.assertEqual(dict(db.execute("SELECT job_id,closed_reason FROM publication_archives")),
                             {"a": "receipt_changed", "b": "evicted"})

    def test_duplicates_incomplete_storage_running_jobs_and_real_failures_rejected(self):
        previous = transcode.transcode_job_snapshot("a")
        for group in ([], [previous, previous], [transcode.transcode_job_snapshot("c")]):
            with self.assertRaises(ValueError):
                transcode.set_historical_archive(group, True, "manual")
        with patch.object(transcode, "_executing", {"a"}), self.assertRaises(ValueError):
            transcode.set_historical_archive([previous], True, "manual")
        with patch.dict(self.store.health, history_complete=False), self.assertRaises(HTTPException):
            transcode.set_historical_archive([previous], True, "manual")
        with self.assertRaises(ValueError):
            transcode.set_historical_archive([previous], True, "trashed")
        self.check_counts(2, 0)

    def test_share_temporarily_offline_neither_retires_nor_reopens_archive(self):
        transcode.set_historical_archive([transcode.transcode_job_snapshot("a")], True, "manual")
        hidden = self.media.with_name("offline")
        self.media.rename(hidden)
        self.restart()
        self.assertEqual([j["id"] for j in transcode.historical_publications(archived=True)], ["a"])
        with self.assertRaises(OSError):
            transcode.set_historical_archive(transcode.historical_publications(), True, "manual")
        hidden.rename(self.media)
        self.restart()
        self.check_counts(1, 1)

    def test_return_of_the_exact_original_resolves_archive_without_forging_a_verification(self):
        original = dict(self.receipt, publication=file_identity(self.first))
        self.store.save(original)
        elsewhere = self.first.with_suffix(".moved")
        self.first.rename(elsewhere)
        self.restart()
        before = self.receipts()
        transcode.set_historical_archive([transcode.transcode_job_snapshot("a")], True, "manual")
        elsewhere.rename(self.first)
        self.restart()
        self.check_counts(1, 0)
        self.assertEqual(transcode.transcode_job_snapshot("a")["status"], "worker_done")
        self.assertEqual(self.receipts(), before)
        self.first.rename(elsewhere)
        self.restart()
        self.check_counts(2, 0)

    def test_admission_is_rechecked_after_smb_probes_before_committing(self):
        seen = []
        observe = publication_archive.observe

        def probe(job, roots):
            seen.append(job["id"])
            return observe(job, roots)

        @contextmanager
        def changed():
            self.assertCountEqual(seen, ["a", "b"])
            if seen:
                raise HTTPException(409, "pause changed")
            yield

        with patch.object(publication_archive, "observe", probe), self.assertRaises(HTTPException):
            transcode.set_historical_archive(transcode.historical_publications(), True, "manual", commit_guard=changed)
        self.restart()
        self.check_counts(2, 0)
