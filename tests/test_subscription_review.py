import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.controller.postprocessing import qbittorrent
from app.controller.postprocessing.qbittorrent import add_reply, historical_receipt
from app.controller.subscription_service import SubscriptionService
from app.controller.subscription_status import present_subscription
from app.controller.subscriptions import subscription_review as review, trial, maintenance
from app.controller.subscriptions.maintenance import Maintenance

AV = "TEST-001"
H = "a" * 40
PATH = "/media/study3/TEST-001/TEST-001.mp4"
ITEM = dict(Id="c"*32, Path=PATH, MediaSources=[dict(Path=PATH, Size=311)])
QB = dict(hash=H, progress=1, amount_left=0, state="stalledUP", content_path=PATH)
REPLY = dict(added_torrent_ids=[H], success_count=1, pending_count=0, failure_count=0)
MSG = "qBittorrent 添加失败: " + json.dumps(REPLY)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(id=AV, download_status="waiting_worker", jellyfin_path=PATH, qb_hash=H,
                        library_status="not_in_library", status="pending")

    def test_reply_requires_one_matching_hash_and_complete_counts(self):
        self.assertEqual(add_reply("OK.", H), ("accepted", ""))
        self.assertEqual(add_reply(json.dumps(REPLY), H.upper()), ("accepted", H))
        self.assertEqual(add_reply(json.dumps(REPLY), "b"*40), ("conflict", ""))
        self.assertEqual(historical_receipt(MSG), H)
        self.assertEqual(historical_receipt(MSG[:-5]), "")
        for patch_ in ({"failure_count":1}, {"pending_count":1}, {"success_count":True},
                       {"added_torrent_ids":[H,H]}, {"added_torrent_ids":["not-a-hash"]}):
            self.assertNotEqual(add_reply(json.dumps(dict(REPLY, **patch_)), H)[0], "accepted")
        self.assertEqual(add_reply("Fails.", H)[0], "rejected")
        self.assertEqual(add_reply("{}", H)[0], "unknown")
        self.assertEqual(add_reply('{"success_count":0,"pending_count":1,"failure_count":0}')[0], "pending")

    def test_historical_receipt_is_evidence_only(self):
        row = dict(self.row, qb_hash="", download_status="error", download_message=MSG)
        result = review.classify(row, QB, None, [ITEM])
        self.assertEqual(result["code"], "add_receipt")
        self.assertNotIn("qb_hash", result["_patch"])
        self.assertNotIn(H, str(maintenance._public(result)))
        present_subscription(row)
        self.assertNotIn(H, str(row))
        self.assertEqual(row["presentation"]["key"], "review")

    def _add(self, reply, after=None):
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_SUBSCRIPTION_PREVIEW="0"))
        self.enterContext(patch.object(qbittorrent, "torrent_info_hash", return_value=H))
        self.enterContext(patch.object(qbittorrent.TorrentClient, "ensure_qb_category",return_value={}))
        self.client = Mock()
        self.client.post.return_value.text = reply
        before, second = Mock(), Mock()
        before.json.return_value = []
        second.raise_for_status.return_value.json.return_value = after or []
        self.client.get.side_effect = [before,second]
        self.enterContext(patch.object(qbittorrent.TorrentClient,"with_qbittorrent_client",
            side_effect=lambda url,cfg,op,**kwargs:op(self.client,"api")))
        return qbittorrent.TorrentClient(Mock()).add_torrent_to_qbittorrent(b"mock","test.torrent",
            dict(url="http://example.invalid",category="demo",tags="tag"))

    def test_success_json_needs_no_second_post_or_delayed_lookup(self):
        result = self._add(json.dumps(REPLY))
        self.assertEqual((result["status"],result["hash"]),("ok", H))
        self.assertEqual((self.client.post.call_count,self.client.get.call_count),(1,1))

    def test_ambiguous_response_only_uses_exact_lookup(self):
        with self.assertRaisesRegex(RuntimeError, "未重复添加"):
            self._add('{"pending_count":1,"failure_count":0,"success_count":0}', [{"hash":"other"}])
        self.assertEqual((self.client.post.call_count,self.client.get.call_count),(1,2))

    def test_conflicting_response_not_accepted_or_exposed(self):
        with self.assertRaises(RuntimeError) as caught:
            self._add(json.dumps(dict(REPLY,added_torrent_ids=["b"*40])))
        self.assertNotIn("added_torrent_ids",str(caught.exception))
        self.assertEqual((self.client.post.call_count,self.client.get.call_count),(1,1))

    def test_no_adoption_or_ambiguous_rebind(self):
        for qb, hits, code in ((None, [ITEM], "qb_missing"),
                               (dict(QB, content_path=PATH + ".other"), [ITEM], "qb_conflict"),
                               (dict(QB, state="missingFiles"), [ITEM], "qb_incomplete"),
                               (QB, [ITEM, ITEM], "multiple"), (QB, [], "unmatched"),
                               (QB, [dict(ITEM,MediaSources=[])], "source")):
            result = review.classify(self.row, qb, None, hits)
            self.assertEqual((result["action"],result["code"]), ("review",code))
            self.assertFalse(result["_patch"])
        self.assertEqual(review.classify(dict(self.row,qb_hash=""), None,None,[ITEM])["code"],"unbound")
        self.assertEqual(review.classify(self.row,QB,None,[ITEM],True)["code"], "task")
        other = dict(self.row, jellyfin_item_id="d"*32)
        self.assertEqual(review.classify(other,QB,None,[ITEM])["code"],"id_changed")
        self.assertEqual(review.classify(other,QB,dict(ITEM,Path="other"),[ITEM])["code"],"path_changed")

    def test_normalize_without_overwriting_identity(self):
        old = dict(self.row, jellyfin_item_id=ITEM["Id"], library_status="in_library",
                   download_message="媒体文件已可用；下载完成，等待算力端；等待 Jellyfin 确认")
        result = review.classify(old, QB, ITEM, [ITEM])
        self.assertEqual(result["action"], "repair")
        self.assertEqual(set(result["_patch"]), {"download_message","download_status"})
        present_subscription(old)
        self.assertEqual(old["presentation"]["key"], "library")
        self.assertNotIn("等待", old["download_message"])
        current = dict(old, **result["_patch"])
        self.assertEqual(review.classify(current, QB, ITEM, [ITEM])["action"], "keep")

    def test_card_states_and_scope(self):
        for job, key in ((None, "review"), (dict(phase="checking"), "waiting"),
                         (dict(phase="downloading"), "downloading"),
                         (dict(phase="processing",record={"item":"i"}), "original"),
                         (dict(phase="processing",upgrade=True), "washing"),
                         (dict(phase="held"), "review")):
            row = dict(self.row)
            present_subscription(row, job)
            self.assertEqual(row["presentation"]["key"], key)
            self.assertEqual(row["presentation"]["scope"], "standard" if job else "history")
        waiting = dict(id=AV, standard_available=True,download_status="not_found", standard_auto=True)
        present_subscription(waiting,enrolled=True)
        self.assertEqual(waiting["presentation"]["scope"],"standard")
        self.assertEqual(waiting["presentation"]["key"],"waiting")


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_INSTANCE_ID="unraid-dev",
            MOVIEMUSE_STANDARD="1", MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        self.enterContext(patch.multiple(trial, ROOT=root, STATE=root/"state.json"))
        self.enterContext(patch.object(maintenance, "_cached", (0, {})))
        trial.write_json(trial.STATE, dict(phase="done",worker="device",library_id="id",jellyfin_url="http://jf",
                                          excluded=[AV], excluded_hashes=[]))
        self.sub = SubscriptionService(root)
        self.sub.subscribe_av(dict(id=AV, title="test"))
        self.sub.update_av_download(AV, dict(status="pending",library_status="not_in_library",
            download_status="error",qb_hash="",download_message=MSG,jellyfin_path=PATH))
        self.old = dict(self.sub.get_subscribed_av()[0])
        self.queue = Mock(draining=False, reload_pending=False)
        self.queue.services.subscriptions.return_value = self.sub
        self.queue.services.postprocess.return_value.tasks_for_av.return_value = []
        self.queue.run.side_effect = lambda lane, fn, *args: fn(*args) or True
        self.service = Maintenance(self.queue)
        self.enterContext(patch.object(review, "inspect_history", side_effect=lambda services, rows, *args:
            [review.classify(row, QB,None,[ITEM]) for row in rows]))

    def plan(self):
        self.service.preview()
        plan = self.service.status()["preview"]
        self.assertEqual(plan["summary"]["history"], {"repair":1})
        self.assertNotIn(H,str(plan))
        self.assertEqual(self.sub.get_subscribed_av(), [self.old])
        self.assertFalse(maintenance.copies.storage().exists())
        return dict(token=plan["token"], action="repair", confirmed=True, ids=[AV])

    def test_preview_requires_explicit_exact_selection_and_single_use(self):
        data = self.plan()
        for changes in ({"token":"none"},{"confirmed":1},{"ids":[]},{"ids":[AV,AV]},
                        {"ids":["other"]},{"action":"cleanup"},{"confirmed":False}):
            with self.assertRaises(HTTPException):
                self.service.confirm(dict(data, **changes))
        self.service.confirm(data)
        self.assertTrue(self.service.status()["results"][0]["ok"])
        self.assertEqual(self.sub.get_subscribed_av()[0]["jellyfin_item_id"], ITEM["Id"])
        self.assertFalse(self.sub.get_subscribed_av()[0].get("qb_hash"))
        self.assertEqual(self.sub.get_subscribed_av()[0]["jellyfin_path"], PATH)
        self.assertEqual(len(list((maintenance.copies.storage()/"history").glob("*.json"))),1)
        with self.assertRaises(HTTPException):
            self.service.confirm(data)
        self.queue.services.notify.assert_not_called()
        self.queue.client.assert_not_called()
        self.queue.compute.post.assert_not_called()

    def test_stale_preview_never_updates_concurrent_changes(self):
        data = self.plan()
        self.sub.update_av_download(AV, dict(download_message="updated"))
        self.service.confirm(data)
        self.assertFalse(self.service.status()["results"][0]["ok"])
        self.assertEqual(self.sub.get_subscribed_av()[0]["download_message"], "updated")

    def test_failed_backup_rolls_back_sql(self):
        def fail(*args):
            raise OSError("offline")
        with self.assertRaises(OSError):
            self.sub.repair_history(self.old, {"download_status":"completed"},fail)
        self.assertEqual(self.sub.get_subscribed_av(),[self.old])
        self.assertFalse(self.sub.repair_history(self.old, {"download_status":"completed","qb_hash":H},fail))

    def test_expiry_and_activation_do_not_backfill(self):
        self.assertEqual(maintenance.copies.policy()["hours"],24)
        self.assertFalse(maintenance.copies.policy()["automatic"])
        self.service.tick(time.time(),[])
        self.queue.run.assert_not_called()
        data = self.plan()
        self.service.plan["expires"] = time.time() - 1
        with self.assertRaises(HTTPException):
            self.service.confirm(data)
        data = self.plan()
        before = time.time()
        self.service.confirm(dict(data,action="policy",hours=24,automatic=True))
        policy=maintenance.copies.policy()
        self.assertFalse(maintenance.copies.automatic_for(policy,before))
        self.assertTrue(maintenance.copies.automatic_for(policy,time.time()+1))
        self.assertEqual(maintenance.copies.deadline(24, before),before+86400)
        self.assertIsNone(maintenance.copies.deadline(-1,before))
        self.assertEqual(maintenance.copies.deadline(0,before),before)
        self.assertEqual(self.sub.get_subscribed_av(),[self.old])
