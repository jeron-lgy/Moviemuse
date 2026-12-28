"""Exercise qB over a local HTTP transport, including the stoppedDL/0% restore."""
import time
import os
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.controller.media_library import MediaLibrary
from app.controller.subscriptions import resident

if __package__:
    from .test_media_library import HASH, LibraryFixture
else:
    from test_media_library import HASH, LibraryFixture


class RecoveryTests(LibraryFixture):
    def setUp(self):
        self.checks = []
        self.pieces = 0
        self.offline = False
        super().setUp()
        self.seed.update(category="sample", tags="two, one", size=6, completed=6)
        self.key_id, = self.apply(self.preview())["done"]
        self.backup = self.library.recycle().dir / (self.key_id + ".torrent")
        self.logged.clear()
        self.now = time.time()
        self.enterContext(patch("time.time", side_effect=lambda: self.now))

    def request(self, req):
        path = req.url.path
        if path.startswith("/api/v2/") and self.offline:
            raise httpx.ConnectError("disconnected", request=req)
        if path.endswith("/properties"):
            return httpx.Response(200, json=dict(total_size=6, pieces_num=2, pieces_have=self.pieces))
        if path.endswith("/recheck"):
            self.checks.append(req.content)
            return httpx.Response(200)
        reply = super().request(req)
        if path.endswith("/add"):
            self.seed.update(progress=0, completed=0, amount_left=6, state="stoppedDL")
        return reply

    def tick(self, seconds=40):
        self.now += seconds
        self.library.reconcile_restores()
        return self.library.recycle().read(self.key_id)

    def complete(self):
        self.seed.update(progress=1, completed=6, amount_left=0, state="stoppedUP", tags="one, two")
        self.pieces = 2

    def test_zero_then_single_recheck_and_stopped_complete(self):
        response = self.manage("restore", self.key_id)
        self.assertTrue(self.backup.exists(), "do not discard the only backup on add acknowledgement")
        self.assertEqual(response["verification"]["phase"], "pending")
        self.assertTrue(self.target.exists() and self.source.exists())
        self.assertFalse(self.preview()["items"])
        self.assertEqual(self.tick()["state"], "verifying")
        self.assertEqual(self.checks, [b"hashes="+HASH.encode()])
        self.tick()
        self.assertEqual(len(self.checks), 1)
        self.assertTrue(self.backup.exists())
        self.complete()
        self.assertEqual(self.tick()["state"], "restored")
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.library.listing()["trash"])
        self.assertEqual(self.logged.count(("POST", "/api/v2/torrents/add")), 1)
        self.assertFalse(any(p.endswith(("/start", "/resume", "/delete")) for _, p in self.logged))

    def test_user_starts_the_torrent_during_final_piece_read(self):
        self.manage("restore", self.key_id)
        self.complete()
        original = self.request

        def started(req):
            response = original(req)
            if req.url.path.endswith("/properties"):
                self.seed["state"] = "uploading"
            return response

        with patch.object(self, "request", side_effect=started):
            result = self.tick()
        self.assertEqual(result["state"], "verifying")
        self.assertEqual(result["verification"]["phase"], "review")
        self.assertTrue(self.backup.exists())
        self.assertFalse(self.checks)
        self.assertFalse(any(p.endswith(("/start", "/resume", "/stop")) for _, p in self.logged))

    def test_existing_check_survives_disconnect_restart_and_duplicate_click(self):
        self.manage("restore", self.key_id)
        self.seed["state"] = "checkingDL"
        self.tick()
        self.assertFalse(self.checks)
        self.offline = True
        self.assertEqual(self.tick()["verification"]["phase"], "waiting")
        self.library = MediaLibrary(self.library.services, self.connect)
        self.assertTrue(self.manage("restore", self.key_id)["ok"])
        with self.assertRaises(HTTPException):
            self.manage("purge", self.key_id)
        self.offline = False
        self.complete()
        self.assertEqual(self.tick(300)["state"], "restored")
        self.assertEqual(self.logged.count(("POST", "/api/v2/torrents/add")), 1)
        self.assertFalse(self.checks)

    def test_missing_pieces_retry_does_not_repeat_file_restoration(self):
        self.manage("restore", self.key_id)
        self.tick()
        self.seed["state"] = "checkingDL"
        self.tick()
        self.seed.update(progress=.5, completed=3, amount_left=3, state="stoppedDL")
        self.pieces = 1
        self.assertEqual(self.tick()["verification"]["phase"], "failed")
        self.assertTrue(self.backup.exists())
        self.manage("recheck", self.key_id)
        self.tick()
        self.assertEqual(len(self.checks), 2)
        self.complete()
        self.assertEqual(self.tick()["state"], "restored")
        self.assertEqual(self.logged.count(("POST", "/api/v2/torrents/add")), 1)

    def test_reading_resume_data_does_not_count_as_checking_pieces(self):
        self.manage("restore", self.key_id)
        self.seed["state"] = "checkingResumeData"
        self.assertEqual(self.tick()["verification"]["phase"], "pending")
        self.assertFalse(self.checks)
        self.seed["state"] = "stoppedDL"
        self.tick()
        self.assertEqual(len(self.checks), 1)
        self.seed.update(completed=3, amount_left=3, progress=.5)
        self.assertEqual(self.tick()["verification"]["phase"], "failed")
        self.assertTrue(self.backup.exists())

    def test_recheck_timeout_does_not_prove_damage_or_prompt_another_post(self):
        self.manage("restore", self.key_id)
        self.tick()
        row = self.tick(185)
        self.assertEqual(row["verification"]["phase"], "failed")
        self.assertIn("未能确认", row["verification"]["message"])
        self.tick(999)
        self.assertTrue(self.backup.exists())
        self.assertEqual(len(self.checks), 1)

    def test_complete_without_rechecking_and_partial_piece_evidence(self):
        self.manage("restore", self.key_id)
        self.complete()
        self.pieces = 1
        self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.assertTrue(self.backup.exists())
        self.complete()
        self.manage("recheck", self.key_id)
        self.assertEqual(self.tick()["state"], "restored")
        self.assertFalse(self.checks)
        self.assertEqual(self.library.recovery_status(), {})
        event, = [e for e in self.library.listing()["events"] if e["action"] == "restored"]
        self.assertEqual(event["verification"]["phase"], "verified")

    def test_offline_before_start_and_invalid_backups_do_not_move_any_files(self):
        self.offline = True
        with self.assertRaises(HTTPException):
            self.manage("restore", self.key_id)
        self.offline = False
        self.backup.write_bytes(b"not the exported torrent")
        with self.assertRaises(HTTPException):
            self.manage("restore", self.key_id)
        self.assertFalse(self.target.exists() or self.source.exists())
        self.assertFalse(self.checks or self.seeds)
        self.assertEqual(self.library.recycle().read(self.key_id)["state"], "recycled")

    def test_user_readds_torrent_before_restore(self):
        self.seeds.append(self.seed)
        with self.assertRaises(HTTPException):
            self.manage("restore", self.key_id)
        self.assertTrue(self.backup.exists())
        self.assertFalse(self.source.exists())
        self.assertFalse(self.checks)

    def test_changed_path_and_user_takeover_are_never_rechecked(self):
        self.manage("restore", self.key_id)
        self.seed["content_path"] = str(self.other)
        self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.seed.update(content_path=str(self.source), state="downloading")
        self.manage("recheck", self.key_id)
        self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.assertFalse(self.checks)
        self.assertTrue(self.backup.exists())
        self.assertNotIn(("POST", "/api/v2/torrents/stop"), self.logged)

    def test_changed_downloader_and_changed_origin_pause_without_readding(self):
        self.manage("restore", self.key_id)
        with patch("app.controller.media_clients.MediaClients.downloader_id", return_value="new-instance"):
            self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.source.write_bytes(b"foreign")
        self.manage("recheck", self.key_id)
        self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.assertFalse(self.checks)
        self.assertTrue(self.backup.exists())
        self.assertEqual(self.logged.count(("POST", "/api/v2/torrents/add")), 1)

    def test_lost_add_ack_reconciles_our_timestamp_not_an_external_replacement(self):
        original = self.request
        def lost(req):
            reply = original(req)
            if req.url.path.endswith("/add"):
                self.seed["added_on"] = int(self.now)
                raise httpx.ReadTimeout("lost", request=req)
            return reply

        with patch.object(self, "request", side_effect=lost):
            self.assertEqual(self.manage("restore", self.key_id)["verification"]["phase"], "waiting")
        self.library = MediaLibrary(self.library.services, self.connect)
        self.tick()
        self.assertEqual(len(self.checks), 1)
        self.seed["added_on"] += 15
        self.complete()
        self.assertEqual(self.tick()["verification"]["phase"], "review")
        self.assertFalse(self.library.recovery_status()[self.key_id]["retry"])
        self.assertTrue(self.backup.exists())
        self.assertEqual(self.logged.count(("POST", "/api/v2/torrents/add")), 1)

    def test_lost_recheck_ack_and_restart_do_not_send_again(self):
        self.manage("restore", self.key_id)
        original = self.request
        def lost(req):
            reply = original(req)
            if req.url.path.endswith("/recheck"):
                raise httpx.ReadTimeout("lost", request=req)
            return reply
        with patch.object(self, "request", side_effect=lost):
            self.assertEqual(self.tick()["verification"]["phase"], "waiting")
        self.library = MediaLibrary(self.library.services, self.connect)
        self.tick()
        self.complete()
        self.assertEqual(self.tick()["state"], "restored")
        self.assertEqual(len(self.checks), 1)

    def test_safe_mode_and_acceptance_do_not_contact_qb(self):
        self.manage("restore", self.key_id)
        self.logged.clear()
        for name in ("MOVIEMUSE_SAFE_MODE", "MOVIEMUSE_ACCEPTANCE"):
            with patch.dict("os.environ", {name: "1"}):
                self.tick()
        self.assertFalse(self.logged or self.checks)
        self.assertTrue(self.backup.exists())

    def test_web_api_reports_real_phases_without_leaking_connection_details(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        self.library.register(app, None)
        with TestClient(app) as client:
            url = "/api/library/manage"
            payload = dict(action="restore", key=self.key_id, confirm=True)
            result = client.post(url, json=payload)
            self.assertEqual(result.json()["verification"]["phase"], "pending")
            active = client.get("/api/library/recoveries")
            self.assertTrue(active.json()[self.key_id]["running"])
            self.assertNotIn("downloader", active.text)
            self.assertNotIn(str(self.source), active.text)
            self.assertEqual(client.post(url, json=dict(payload, action="recheck", confirm=False)).status_code, 400)
            self.assertEqual(client.post(url, json=dict(payload, action="purge")).status_code, 409)
            self.complete()
            self.tick()
            self.assertFalse(client.get("/api/library/recoveries").json())

    def test_network_check_does_not_hold_library_lock(self):
        import threading
        self.manage("restore", self.key_id)
        self.complete()
        entered, release = threading.Event(), threading.Event()
        original = self.request
        def stalled(req):
            if req.url.path.endswith("/properties"):
                entered.set()
                release.wait(3)
            return original(req)
        with patch.object(self, "request", side_effect=stalled):
            self.now += 25
            worker = threading.Thread(target=self.library.reconcile_restores)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.library.lock.acquire(timeout=.3))
                self.library.lock.release()
                self.library.reconcile_restores()
            finally:
                release.set()
                worker.join(5)
        self.assertEqual(self.library.recycle().read(self.key_id)["state"], "restored")

    def test_clip_edited_in_place_after_a_failed_piece_is_rechecked_but_not_replaced(self):
        self.manage("restore", self.key_id)
        self.tick()
        self.seed.update(completed=3, amount_left=3, progress=.5)
        self.tick()
        self.source.write_bytes(b"repair")
        self.manage("recheck", self.key_id)
        self.tick()
        self.assertEqual(len(self.checks), 2)
        self.seed.update(completed=4, amount_left=2, progress=.66)
        self.tick()
        self.source.rename(self.source.with_suffix(".replaced"))
        self.source.write_bytes(b"repair")
        with self.assertRaises(HTTPException):
            self.manage("recheck", self.key_id)
        self.assertTrue(self.backup.exists())


class LinkedRecoveryTests(LibraryFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(resident, "jobs", return_value=[]))
        self.target.unlink()
        os.link(self.source, self.target)
        self.library.listing(True)
        self.key_id, = self.apply(self.preview())["done"]
        self.recycle = self.library.recycle()
        self.pairs = list(self.recycle.files(self.recycle.read(self.key_id)))
        self.backup = self.recycle.dir / (self.key_id + ".torrent")

    @staticmethod
    def split_link(path):
        info = path.stat()
        contents = path.read_bytes()
        path.unlink()
        path.write_bytes(contents)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_split_link_with_unchanged_bytes_in_trash_is_not_restored_as_two_copies(self):
        dst, = [p for src, p, _ in self.pairs if src == self.target]
        self.split_link(dst)
        with self.assertRaises(HTTPException) as exc:
            self.manage("restore", self.key_id)
        self.assertIn("硬链接", exc.exception.detail)
        self.assertTrue(self.backup.exists())
        self.assertFalse(self.target.exists() or self.seeds)

    def test_link_split_during_qb_check_cannot_report_success(self):
        self.manage("restore", self.key_id)
        self.assertTrue(self.source.samefile(self.target))
        self.split_link(self.target)
        self.seed.update(completed=6, size=6)
        with patch("time.time", return_value=time.time()+10):
            self.library.reconcile_restores()
        self.assertTrue(self.backup.exists())
        record = self.recycle.read(self.key_id)
        self.assertEqual(record["state"], "verifying")
        self.assertIn("硬链接", record["verification"]["message"])
