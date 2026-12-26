import hashlib
import os
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

from app.controller.postprocessing import identity


class CaptionHandoff(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ("mmdev-" + "a"*16)
        self.folder.mkdir()
        self.output = self.folder / "example.mp4"
        self.output.write_bytes(b"unchanged")
        self.digest = hashlib.sha256(self.output.read_bytes()).hexdigest()
        self.task = dict(id="task", task_type="subscription", status="worker_done", input_path="source",
                         output_path=str(self.output), torrent_hash="hash", data={
            "worker_id":"worker","worker_job_id":"job",
            "instant_play":dict(owner="owner", run=self.folder.name, source="source", hash="hash"),
            "worker_done":dict(status="worker_done", job_id="job", task_id="task", worker_id="worker",
                               output_sha256=self.digest)})
        self.hashes = self.enterContext(patch.object(identity, "output_digest", wraps=identity.output_digest))
        self.enterContext(patch.object(identity, "rewrite_backend_path_to_console", side_effect=lambda p:p))
        self.cache = self.enterContext(patch.object(identity, "_handoffs", OrderedDict()))

    def check(self):
        return identity.verify_output(self.task, str(self.output))

    def generate(self):
        self.check()
        self.task["status"]="subtitle_validating"
        self.task["data"].update(subtitle_worker_id="worker", subtitle_job_id="s", subtitle_status=dict(status="completed",id="s"))

    def test_exact_match_consumed_once_posix_only(self):
        self.generate()
        self.check()
        self.assertEqual(self.hashes.call_count, 1 if os.name=="posix" else 2)
        self.assertEqual(len(self.cache), 0)
        self.check()
        self.assertEqual(self.hashes.call_count, 2 if os.name=="posix" else 3)

    def test_tamper_preserves_size_and_mtime(self):
        self.generate()
        stat = self.output.stat()
        self.output.write_bytes(b"corrupted")
        os.utime(self.output, ns=(stat.st_atime_ns,stat.st_mtime_ns))
        with self.assertRaisesRegex(ValueError,"成品内容"):
            self.check()

    def test_migration_rehashes_unchanged_content(self):
        self.generate()
        stat = self.output.stat()
        moved = self.folder / "new"
        moved.write_bytes(b"unchanged")
        os.utime(moved, ns=(stat.st_atime_ns,stat.st_mtime_ns))
        moved.replace(self.output)
        self.check()
        self.assertEqual(self.hashes.call_count,2)

    def test_unrelated_jobs_other_receipts_expiry_and_restarts_are_not_trusted(self):
        for case in ("owner","job","restart","subtitle","worker","age","other","status"):
            with self.subTest(case=case):
                self.cache.clear()
                self.hashes.reset_mock()
                self.task["status"]="worker_done"
                self.task["task_type"]="subscription"
                self.generate()
                data=self.task["data"]
                if case=="owner":
                    data["instant_play"]["owner"]+="x"
                elif case=="job":
                    data["worker_job_id"]=data["worker_done"]["job_id"]="second"
                elif case=="restart":
                    self.cache.clear()
                elif case=="subtitle":
                    data["subtitle_status"]["id"]="other"
                elif case=="worker":
                    data["subtitle_worker_id"]="another worker"
                elif case=="age":
                    for key in self.cache:
                        self.cache[key]=(0,self.cache[key][1])
                elif case=="other":
                    self.task["task_type"]="standard_upgrade"
                elif case=="status":
                    self.task["status"]="completed"
                self.check()
                self.assertEqual(self.hashes.call_count,2)

    def test_digest_change_and_link_never_bypass_proof(self):
        self.generate()
        self.task["data"]["worker_done"]["output_sha256"]="0"*64
        with self.assertRaises(ValueError):
            self.check()
        self.task["data"]["worker_done"]["output_sha256"]=self.digest
        try:
            os.link(self.output,self.folder/"extra")
        except OSError:
            self.skipTest("no link support")
        self.check()
        self.assertEqual(self.hashes.call_count,3)
