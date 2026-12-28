"""A single Jellyfin item can outlive several verified standard-library releases."""
import os
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from app.controller.media_clients import MediaClients
from app.controller.media_links import MediaLinks, key_for
from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing import standard
from app.controller.subscriptions import maintenance, resident, trial
from app.controller.torrents import torrent_info_hash
from app.shared.transcode_output import file_identity, output_digest

if __package__:
    from .test_media_library import AV, HASH, ITEM, LibraryFixture
else:
    from test_media_library import AV, HASH, ITEM, LibraryFixture


class PlaybackHistoryTests(LibraryFixture):
    def setUp(self):
        super().setUp()
        self.post = PostprocessService(self.data)
        self.library.services.postprocess = lambda: self.post
        self.jobs = [self.job]
        self.enterContext(patch.object(resident, "jobs", side_effect=lambda: list(self.jobs)))
        self.active = self.enroll(self.job, self.source, self.work, 720)

    def enroll(self, job, source, work, height, base=None):
        task = self.post.create_task(av_id=AV, task_type="standard_upgrade" if base else "subscription",
                                     source_version_id=base["version"] if base else "",
                                     data={"upgrade": base} if base else {})
        self.post.bind_qb_torrent(task_id=task["id"], av_id=AV, torrent_hash=job["hash"],
                                  category="moviemuse-new", tags=job["run"], save_path=str(source.parent))
        digest = output_digest(self.target)
        job.update(task=task["id"], product_size=self.target.stat().st_size,
                   verified_profile={"height": height, "torrent_hash": job["hash"]},
                   record=dict(hash=job["hash"], run=job["run"], item=ITEM, owner="1"*32, path=str(self.target),
                               source=str(source), identity=file_identity(source), sha256=output_digest(source)),
                   change=dict(product=file_identity(self.target), digest=digest, subtitle_digest=output_digest(self.side)))
        version = self.post.add_version(av_id=AV, path=str(work if base else self.target),
            source_type="subscription", codec="av1", has_chinese_subtitle=True,
            file_size=self.target.stat().st_size, status="ready" if base else "active",
            metadata=dict(task_id=task["id"], output_sha256=digest, release_profile=job["verified_profile"]))
        self.post.update_task(task["id"], status="completed", input_path=str(source), output_path=str(work),
                              data={"version_id": version["id"]})
        return version

    def upgrade(self, height=1080, *, digest=None):
        old = self.jobs[-1]
        base = dict(version=self.active["id"], hash=old["hash"], run=old["run"], item=ITEM)
        index = len(self.jobs)
        job = dict(av=AV, hash=digest or str(index)*40, run="mmstd-" + str(index)*16, phase="done",
                   source=AV+".mp4", upgrade=base)
        slot, work = standard.paths(job)
        files, retained = {}, {}
        for n, (role, path) in enumerate((("video", self.target), ("caption", self.side))):
            key = str(index)+str(n)
            backup = path.with_name(".moviemuse-"+key*16+".retained")
            path.rename(backup)
            path.write_bytes(f"edition-{role}-{index}".encode())
            retained[role] = str(backup)
            files[role] = dict(backup=backup.name, stage=".moviemuse-"+key*16+".part",
                               digest=output_digest(path), old_digest=output_digest(backup))
        work.parent.mkdir(parents=True)
        work.write_bytes(self.target.read_bytes())
        slot.source.parent.mkdir(parents=True)
        slot.source.write_bytes(b"source")
        version = self.enroll(job, slot.source, work, height, base)
        job["change"]["files"] = files
        job["record"]["upgrade"] = old["run"]
        self.assertTrue(self.post.confirm_standard_upgrade(task_id=job["task"], previous_id=base["version"],
            version_id=version["id"], path=str(self.target), retained=retained,
            metadata={"verified_decode": {"output_sha256": job["change"]["digest"]}}))
        self.jobs.append(job)
        self.seeds.append(dict(self.seed, hash=job["hash"], content_path=str(slot.source), save_path=str(slot.source.parent)))
        self.subs.update_av_download(AV, dict(qb_hash=job["hash"]))
        self.active = version
        return retained

    def card(self):
        items = self.library.listing(True)["items"]
        self.assertEqual(len(items), 1)
        return items[0]

    def test_same_playback_path_has_one_current_origin_and_a_read_only_history(self):
        self.library.automatic(dict(enabled=True, confirm=True))
        self.assertEqual(self.library.listing(True)["coverage"]["armed"], 1)
        retained = self.upgrade()
        self.jobs.reverse()  # database/journal order is not version identity
        card = self.card()
        self.assertFalse(card.get("reason"), card)
        self.assertEqual(card["hash"], "1"*40)
        self.assertEqual(card["current_version"]["id"], self.active["id"])
        self.assertEqual(card["source_profile"]["height"], 1080)
        self.assertEqual(card["original"], self.seeds[1]["content_path"])
        self.assertEqual([x["hash"] for x in card["previous_versions"]], [HASH])
        self.assertEqual(card["previous_versions"][0]["path"], retained["video"])
        self.assertEqual(self.library.coverage["linked"], 1)
        self.assertEqual(self.library.coverage["armed"], 0)
        item, = self.preview()["items"]
        self.assertEqual(item["hash"], "1"*40)
        self.assertEqual(item["previous_versions"][0]["hash"], HASH)
        self.assertTrue(set(retained.values()).isdisjoint(f["path"] for f in item["files"]))
        self.assertFalse(any(method == "POST" for method, _ in self.logged))

    def test_source_recycle_is_explained_without_granting_cleanup_authority(self):
        self.library.automatic(dict(enabled=True, confirm=True))
        self.card()
        self.assertTrue(self.apply(self.preview("source", False))["done"])
        card = self.card()
        self.assertTrue(card.get("source_recycled"), card)
        self.assertTrue(card["blocked"])
        self.assertFalse(card["original"])
        self.assertEqual(card["current_version"]["task"], self.job["task"])
        self.assertIn("回收站", card["reason"])
        self.assertEqual(self.library.coverage["armed"], 0)
        self.assertIn("原片已回收", self.preview("source", False)["skipped"][0]["reason"])
        self.assertTrue(self.preview("playback", False)["items"])
        self.seeds.append(self.seed)
        self.assertFalse(self.card().get("source_recycled"))
        self.seeds.clear()
        self.source.write_bytes(b"replacement")
        self.assertFalse(self.card().get("source_recycled"))
        self.assertTrue(self.card()["blocked"])

    def test_recycled_upgrade_explains_all_blocked_scopes_and_preserves_history(self):
        raw = b"d4:infod6:lengthi6e4:name12:TEST-101.mp47:privatei1eee"
        digest = torrent_info_hash(raw)
        self.assertTrue(digest)
        retained = self.upgrade(digest=digest)
        self.card()
        with patch.object(MediaClients, "export", return_value=raw) as export, \
                patch.object(MediaClients, "detach", side_effect=lambda seed: self.seeds.pop()):
            self.assertTrue(self.apply(self.preview("source", False))["done"])
        export.assert_called_once_with(digest)
        card = self.card()
        self.assertTrue(card["source_recycled"] and card["blocked"])
        self.assertEqual(card["previous_versions"][0]["path"], retained["video"])
        self.assertEqual([t["hash"] for t in self.seeds], [HASH])
        for mode in ("source", "playback", "all"):
            result = self.preview(mode, False)
            self.assertFalse(result["items"])
            self.assertIn("原片已回收", result["skipped"][0]["reason"])

    def test_source_recycle_requires_matching_receipt_and_intact_backups(self):
        self.card()
        self.assertTrue(self.apply(self.preview("source", False))["done"])
        recycle = self.library.recycle()
        row, = recycle.entries()
        with patch.object(type(recycle), "entries", return_value=[dict(row, version_ref=[])]):
            self.assertFalse(self.card().get("source_recycled"))
        with patch.object(type(recycle), "entries", return_value=[row, row]):
            self.assertFalse(self.card().get("source_recycled"))
        backup = recycle.dir / (row["key"] + ".torrent")
        raw = backup.read_bytes()
        backup.write_bytes(b"damaged")
        self.assertFalse(self.card().get("source_recycled"))
        backup.write_bytes(raw)
        self.assertTrue(self.card()["source_recycled"])
        dst, = [dst for _, dst, info in recycle.files(row) if info["role"] == "做种原片"]
        dst.unlink()
        self.assertFalse(self.card().get("source_recycled"))
        self.assertTrue(self.card()["blocked"])

    def test_chain_does_not_require_old_seed_or_old_subtitles(self):
        first = self.upgrade()
        self.assertTrue(self.preview("playback", False)["skipped"])  # stale cached card
        self.card()
        plan = self.preview("playback", False)
        self.assertTrue(plan["items"])
        self.upgrade(2160)
        Path(first["caption"]).unlink()
        self.seeds.pop(0)
        card = self.card()
        self.assertFalse(card.get("reason"), card)
        self.assertEqual([v["height"] for v in card["previous_versions"]], [1080, 720])
        self.assertFalse(card["previous_versions"][1]["subtitle_present"])
        self.assertEqual(card["previous_versions"][1]["seed_state"], "missing")
        self.assertTrue(self.apply(plan)["skipped"])
        self.assertTrue(self.target.is_file())

    def test_valid_chain_without_subscription_is_viewable_but_never_auto_armed(self):
        self.upgrade()
        self.library.automatic(dict(enabled=True, confirm=True))
        with patch.object(self.subs, "get_subscribed_av", return_value=[]):
            card = self.card()
            self.assertFalse(card.get("reason"))
            self.assertEqual(self.library.coverage["armed"], 0)
            self.assertEqual(self.preview()["items"][0]["hash"], "1"*40)

    def test_late_unrelated_task_and_cycle_are_not_folded_into_history(self):
        self.upgrade()
        task = self.post.create_task(av_id=AV, task_type="subscription")
        self.post.update_task(task["id"], status="completed", input_path=str(self.root / "unrelated.mp4"),
                              output_path=str(self.target), torrent_hash="d"*40)
        self.assertTrue(self.card().get("blocked"))
        self.assertFalse(self.preview()["items"])
        self.post.update_version(self.active["id"], metadata={"previous_id": self.active["id"]})
        self.assertTrue(self.card().get("blocked"))
        self.assertFalse(self.preview()["items"])

    def test_revalidate_player_and_tasks_on_commit_even_without_page_refresh(self):
        self.upgrade()
        self.card()
        preview = self.preview()
        self.absent = True
        self.assertTrue(self.apply(preview)["skipped"])
        self.absent = False
        preview = self.preview()
        task = self.post.create_task(av_id=AV, task_type="subscription")
        self.post.update_task(task["id"], status="completed", input_path=str(self.root / "foreign.mp4"),
                              output_path=str(self.target), torrent_hash="d"*40)
        self.assertTrue(self.apply(preview)["skipped"])
        self.assertTrue(self.target.exists())
        self.assertFalse(any(method == "POST" for method, _ in self.logged))

    def test_long_history_is_not_truncated_by_list_page_size(self):
        self.upgrade()
        with self.post._connect() as db:
            db.executemany("INSERT INTO media_versions SELECT ?," +
                           ",".join(row[1] for row in db.execute("PRAGMA table_info(media_versions)") if row[1] != "id")
                           + " FROM media_versions WHERE id=?",
                           [(f"older-{i}", self.jobs[1]["upgrade"]["version"]) for i in range(510)])
        self.assertFalse(self.card().get("blocked"))
        self.assertEqual(len(self.card()["previous_versions"]), 1)

    def test_true_conflict_does_not_guess_from_subscribed_hash(self):
        self.upgrade()
        self.post.add_version(av_id=AV, path=str(self.work), source_type="subscription", status="active")
        self.assertTrue(self.card().get("blocked"))
        self.assertIn("活动版本", self.card()["reason"])
        self.assertFalse(self.preview()["items"])

    def test_failed_or_incomplete_chain_is_not_a_cleanup_authority(self):
        self.upgrade()
        self.jobs[-1]["upgrade"]["run"] = "mmstd-"+"f"*16
        self.assertTrue(self.card().get("blocked"))
        self.assertFalse(self.preview()["items"])

    def test_switch_in_progress_never_mislabels_the_new_file_as_a_conflict(self):
        self.upgrade()
        self.jobs[-1]["phase"] = "settling"
        self.subs.update_av_download(AV, dict(qb_hash=HASH))
        card = self.card()
        self.assertEqual(card["upgrade_state"], "switching")
        self.assertFalse(card.get("blocked"))
        self.assertFalse(self.preview()["items"])
        self.assertEqual(self.library.coverage["armed"], 0)
        self.jobs[-1]["phase"] = "done"
        self.assertIn("订阅", self.card()["reason"])
        self.assertFalse(self.preview()["items"])

    def test_an_unavailable_downloader_is_not_a_version_conflict(self):
        self.upgrade()
        with patch("app.controller.media_clients.MediaClients.torrents", side_effect=httpx.ConnectError("offline")):
            card = self.card()
        self.assertEqual(card["current_version"]["seed_state"], "unknown")
        self.assertFalse(card.get("blocked"))

    def test_replacing_file_preserving_size_and_time_needs_review(self):
        self.upgrade()
        original = self.target.stat()
        self.target.rename(self.target.with_suffix(".displaced"))
        self.target.write_bytes(b"x"*original.st_size)
        os.utime(self.target, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertTrue(self.card().get("blocked"))
        self.assertFalse(self.preview("playback", False)["items"])

    def test_offline_does_not_turn_a_replaced_file_into_a_verified_version(self):
        self.upgrade()
        self.target.write_bytes(b"not the verified output")
        with patch("app.controller.media_clients.MediaClients.torrents", side_effect=httpx.ConnectError("offline")):
            card = self.card()
        self.assertTrue(card.get("blocked"))
        self.assertNotIn("current_version", card)

    def test_a_superseded_receipt_cannot_be_reused_if_its_successor_is_lost(self):
        versions, bindings = self.post.library_lineage([AV])
        versions[0]["status"] = "superseded"
        with patch.object(self.post, "library_lineage", return_value=(versions, bindings)):
            self.assertTrue(self.card().get("blocked"))
            self.assertFalse(self.preview()["items"])

    def test_missing_item_and_live_upgraded_item_can_coexist_in_same_library(self):
        self.upgrade()
        ledger = MediaLinks(self.data)
        other = str(self.target.parent.parent / "TEST-991" / "TEST-991.mp4")
        ledger.rows[key_for(other)] = dict(path=other, ids=["b"*32], av="TEST-991",
                                           hash="", original="", binding="历史订阅")
        ledger.save()
        with patch("app.controller.media_clients.MediaClients.missing", return_value=True):
            items = self.library.listing(True)["items"]
        self.assertEqual([card["path"] for card in items if card.get("pending")], [other])
        self.assertEqual([card["path"] for card in items if card.get("current_version")], [str(self.target)])

    def test_invalid_journal_path_blocks_only_the_corresponding_standard_item(self):
        self.jobs.append(dict(self.job, av="TEST-992", source="../bad.mp4", record={}))
        self.assertEqual(self.card()["current_version"]["id"], self.active["id"])
        self.job["source"] = "../bad.mp4"
        self.assertTrue(self.card().get("blocked"))
        self.assertFalse(self.preview()["items"])

    def test_work_copy_preview_distinguishes_retired_version_from_current_receipt(self):
        self.upgrade()
        ctrl = maintenance.Maintenance(Mock(services=self.library.services))
        ctrl.progress["finished"] = 0
        rows = {AV: self.subs.get_subscribed_av()[0]}
        with patch.object(trial, "ROOT", self.data), patch.object(maintenance, "_cached", None), \
                patch.object(maintenance.review, "groups", return_value=(rows, {AV}, set())), \
                patch.object(maintenance.review, "inspect_history", return_value=[]), \
                patch.object(maintenance.copies, "worker_inventory", return_value=None):
            ctrl._preview(False)
            retired, active = ctrl.plan["copies"]
            self.assertEqual(retired["action"], "superseded", retired)
            self.assertNotIn("_evidence", retired)
            self.assertFalse(retired.get("can_archive"))
            self.assertEqual(active["action"], "review")  # current Worker still needs to be reachable
            self.assertEqual(ctrl.plan["summary"]["due_bytes"], 0)
            self.jobs[-1]["upgrade"]["hash"] = "c"*40
            ctrl._preview(False)
            self.assertEqual([i["action"] for i in ctrl.plan["copies"]], ["review", "review"])
