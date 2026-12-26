"""History-only plans use disposable SQLite and read-only HTTP fixtures."""

from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
import httpx

from app.controller.postprocess_service import PostprocessService
from app.controller.subscription_service import SubscriptionService
from app.controller.subscription_status import present_subscription
from app.controller.subscriptions import history_links, maintenance, resident, trial

AV = "TEST-001"
LEGACY = "/media/study3/TEST-001.mp4"
AV1 = "/media/study_h265/TEST-001/TEST-001.mp4"
HASH = "d" * 40
OLD = "b" * 32
NEW = "f" * 32


def video(key=NEW, path=AV1, codec="av1"):
    return dict(Id=key, Name=AV + " test", Path=path, RunTimeTicks=7200 * 10_000_000,
                UserData=dict(Played=False, PlaybackPositionTicks=301 * 10_000_000, IsFavorite=True),
                MediaSources=[dict(Id=key, Path=path, Size=2000,
                                   MediaStreams=[dict(Type="Video", Codec=codec, Height=1080, Width=1920)])])


class HistoryLinkTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_INSTANCE_ID="unraid-dev",
            MOVIEMUSE_STANDARD="1", MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"))
        self.enterContext(patch.multiple(trial, ROOT=root/"trial", STATE=root/"trial"/"state.json"))
        self.enterContext(patch.object(maintenance, "_cached", (0, {})))
        trial.ROOT.mkdir()
        trial.write_json(trial.STATE, dict(phase="done", worker="device", library_id="id", jellyfin_url="http://jf",
                                          excluded=[AV], excluded_hashes=[]))
        self.sub = SubscriptionService(root)
        self.post = PostprocessService(root)
        self.sub.subscribe_av(dict(id=AV, title=AV))
        self.update(status="in_library", library_status="in_library", library_confirmed_at=12,
                    library_checked_at=15, library_notification_armed=True, jellyfin_item_id=OLD,
                    jellyfin_item_name=AV, jellyfin_path=AV1, download_status="completed",
                    download_message="后处理完成，等待 Jellyfin 确认", qb_hash=HASH)
        self.queue = Mock(draining=False, reload_pending=False)
        self.queue.services.subscriptions.return_value = self.sub
        self.queue.services.postprocess.return_value = self.post
        self.queue.run.side_effect = lambda lane, fn, *args: fn(*args) or True
        self.svc = maintenance.Maintenance(self.queue)
        self.items = [video()]
        self.torrents = [dict(hash="c"*40, content_path="/media/foreign.mp4", state="queuedUP",
                              progress=1, amount_left=0)]
        self.old_status = 404
        self.length = 2000
        self.enterContext(patch.object(trial, "check_settings", return_value={
            "jellyfin": dict(url="http://jf", username="test", api_key="fake"),
            "qbittorrent": dict(api_key="test-key")}))
        client = httpx.Client
        self.enterContext(patch.object(httpx, "Client", side_effect=lambda **kw:
            client(**kw, transport=httpx.MockTransport(self.request))))

    def request(self, req):
        self.assertIn(req.method, ("GET", "HEAD"))
        path = req.url.path
        if path.endswith("/torrents/info"):
            return httpx.Response(200, json=self.torrents)
        if path == "/Users":
            return httpx.Response(200, json=[dict(Id="test-user", Name="test")])
        if path == "/Items":
            ids = req.url.params.get("Ids")
            query = req.url.params.get("SearchTerm")
            rows = [i for i in self.items if not ids or i["Id"] in ids.split(",")]
            if query:
                rows = [i for i in rows if trial.matches_title(query, {"title":i["Name"]})]
            return httpx.Response(200, json=dict(Items=rows, TotalRecordCount=len(rows)))
        if path.startswith("/Users/test-user/Items/"):
            return httpx.Response(self.old_status)
        if path.endswith("/stream"):
            self.assertEqual((req.method, req.url.params["static"]), ("HEAD", "true"))
            return httpx.Response(200, headers={"content-length":str(self.length)})
        raise AssertionError(path)

    def update(self, **values):
        self.sub.update_av_download(AV, values)

    def row(self):
        return deepcopy(next(r for r in self.sub.get_subscribed_av() if r["id"] == AV))

    def plan(self, tier, action):
        before = self.row()
        self.svc.preview_history()
        state = self.svc.status()
        self.assertEqual(state["state"], "done", state)
        self.preview = state["preview"]
        self.assertTrue(self.preview["history_only"])
        self.assertEqual(self.preview["copies"], [])
        self.assertEqual(self.row(), before)
        self.assertNotIn(HASH, str(self.preview))
        self.assertNotIn("test-key", str(self.preview))
        self.item = next(r for r in self.preview["subscriptions"] if r["id"] == AV)
        self.assertNotIn("_targets", self.item)
        self.assertEqual((self.item.get("tier"), self.item["action"]), (tier, action), self.item)
        payload = dict(ids=[AV], confirmed=True, token=self.preview["token"], action=action)
        if self.item.get("target"):
            payload["targets"] = {AV:self.item["target"]}
        return payload

    def submit(self, payload, success=True):
        self.svc.confirm(payload)
        result = self.svc.status()
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(result["results"][0]["ok"], success, result)
        self.queue.services.notify.assert_not_called()
        self.queue.client.assert_not_called()
        self.queue.compute.get.assert_not_called()
        self.queue.compute.post.assert_not_called()

    def test_a_only_repairs_two_download_fields_and_keeps_warning(self):
        self.items = [video(OLD)]
        self.update(download_status="downloaded", download_message="qBittorrent 已完成，等待确认输入文件")
        before = self.row()
        data = self.plan("A", "align")
        for change in (dict(action="repair"), dict(action="policy"), dict(action="cleanup"),
                       dict(targets={AV:"other"}), dict(action="rebind")):
            with self.assertRaises(HTTPException):
                self.svc.confirm(dict(data, **change))
        self.submit(data)
        after = self.row()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"download_status","download_message"})
        self.assertEqual(after["download_status"], "completed")
        self.assertEqual(after["qb_hash"], HASH)
        self.assertNotIn("等待", after["download_message"])
        self.plan("A", "keep")
        with self.assertRaises(HTTPException):
            self.svc.confirm(data)

    def test_b_same_path_needs_its_own_confirmed_target(self):
        before = self.row()
        data = self.plan("B", "rebind")
        for change in (dict(confirmed=False), dict(targets={}), dict(targets={AV:NEW}),
                       dict(action="relocate"), dict(action="repair"), dict(ids=[AV,AV]),
                       dict(jellyfin_path=LEGACY), dict(action="choose")):
            with self.assertRaises(HTTPException):
                self.svc.confirm(dict(data, **change))
        self.submit(data)
        after = self.row()
        self.assertEqual(after["jellyfin_item_id"], NEW)
        self.assertEqual(after["library_confirmed_at"], 12)
        self.assertEqual(after["jellyfin_path"], AV1)
        self.assertEqual(after["qb_hash"], HASH)
        self.assertEqual(after["library_notification_armed"], before["library_notification_armed"])
        journal, = (maintenance.copies.storage()/"history").glob("*.json")
        values = json.loads(journal.read_bytes())
        self.assertEqual(values["action"], "rebind")
        self.assertEqual(values["before"]["jellyfin_item_id"], OLD)
        self.assertNotIn("jellyfin_path", values["after"])
        with self.assertRaises(HTTPException):
            self.svc.confirm(data)

    def test_c_relocation_keeps_qb_and_no_task_or_wash(self):
        self.update(jellyfin_path=LEGACY, qb_hash="", download_status="searching")
        before = self.row()
        data = self.plan("C", "relocate")
        self.assertEqual(self.item["original_path"], LEGACY)
        self.assertEqual(self.item["options"][0]["path"], AV1)
        self.submit(data)
        after = self.row()
        self.assertEqual(after["jellyfin_path"], AV1)
        self.assertEqual(after["jellyfin_item_id"], NEW)
        self.assertEqual(after["wash"], before["wash"])
        self.assertEqual(after["qb_hash"], "")
        self.assertEqual(self.post.tasks_for_av(AV), [])

    def test_d_multiple_versions_are_display_only_even_after_expiration(self):
        self.items.append(video(OLD))
        self.items[0] = video(NEW, LEGACY, "h264")
        before = self.row()
        data = self.plan("D", "keep")
        self.assertEqual(self.item["options"][0]["position"], 301)
        with self.assertRaises(HTTPException):
            self.svc.confirm(dict(data, action="choose", targets={AV:self.item["options"][0]["key"]}))
        for delta in (1, maintenance.TTL+1):
            row = deepcopy(before)
            with patch.object(time,"time",return_value=self.preview["created"]+delta):
                present_subscription(row, finding=maintenance.current_finding(row))
            self.assertEqual(row["presentation"]["key"], "library")
            self.assertIn("多个版本",row["presentation"]["note"])
        self.assertEqual(self.row(),before)

    def test_e_requires_exact_single_choice_and_never_adopts_download(self):
        self.items.append(video("a"*32, LEGACY, "h264"))
        self.update(jellyfin_item_id="",library_status="not_in_library",status="pending",
                    jellyfin_path=LEGACY,download_status="waiting_worker")
        self.torrents[0].update(hash=HASH,content_path=AV1)
        data = self.plan("E", "choose")
        self.assertEqual(self.item["qb"],"conflict")
        self.assertNotIn("targets",data)
        choices = self.item["options"]
        self.assertEqual([i["download"] for i in choices],["none","original"])
        for change in (dict(targets={AV:"forged"}),dict(action="repair"),dict(action="align"),
                       dict(targets={AV:choices[1]["key"], "other":"x"}),{}):
            with self.assertRaises(HTTPException):
                self.svc.confirm(dict(data,**change))
        self.submit(dict(data,targets={AV:choices[1]["key"]}))
        after = self.row()
        self.assertEqual(after["jellyfin_item_id"],NEW)
        self.assertEqual(after["qb_hash"],HASH)
        self.assertEqual(after["library_confirmation_source"],"history_manual")
        self.assertEqual(after["download_status"],"waiting_worker")
        self.plan("D","keep")

    def two_choices(self):
        self.items.append(video("a"*32, LEGACY, "h264"))
        other = "TEST-002"
        self.sub.subscribe_av(dict(id=other, title=other))
        self.sub.update_av_download(other,dict(download_status="waiting_worker"))
        item = video("e"*32, AV1.replace(AV,other))
        item["Name"] = other
        self.items.append(item)
        data = self.plan("E", "choose")
        decision = dict(data, targets={AV:self.item["options"][0]["key"]})
        other_row = next(r for r in self.preview["subscriptions"] if r["id"] == other)
        self.assertEqual(other_row["action"],"choose")
        return other, decision, other_row["options"][0]["key"]

    def test_batch_requires_one_exact_choice_per_title_and_rejects_replay(self):
        other, decision, key = self.two_choices()
        target = decision["targets"][AV]
        batch = dict(decision, ids=[AV, other], targets={AV:target, other:key})
        for invalid in ({AV:target}, {AV:key,other:target}, {AV:[target,key],other:key},
                        {AV:target,other:key,"extra":key}, {AV:target,other:""}):
            with self.assertRaises(HTTPException):
                self.svc.confirm(dict(batch,targets=invalid))
        self.svc.confirm(batch)
        state = self.svc.status()
        self.assertEqual([r["ok"] for r in state["results"]], [True,True])
        self.assertNotIn("preview",state)
        self.assertEqual({r["id"]:r["jellyfin_item_id"] for r in self.sub.get_subscribed_av()},
                         {AV:"a"*32, other:"e"*32})
        self.assertEqual(len(list((maintenance.copies.storage()/"history").glob("*.json"))),2)
        with self.assertRaises(HTTPException):
            self.svc.confirm(batch)
        self.queue.services.notify.assert_not_called()
        self.queue.compute.post.assert_not_called()

    def test_batch_cannot_assign_one_playback_item_or_file_to_two_titles(self):
        other, decision, key = self.two_choices()
        targets = {**decision["targets"], other:key}
        proofs = {row["id"]:row["_targets"][targets[row["id"]]] for row in self.svc.plan["subscriptions"]}
        for field in ("item", "path"):
            with self.subTest(field=field), patch.dict(proofs[other], {field:proofs[AV][field]}):
                with self.assertRaises(HTTPException) as error:
                    self.svc.confirm(dict(decision, ids=[AV, other], targets=targets))
                self.assertEqual(error.exception.status_code, 409)
                self.assertEqual(self.svc.status()["preview"]["token"], decision["token"])

    def test_batch_refuses_stale_target_and_removes_success_from_remaining_plan(self):
        other, decision, key = self.two_choices()
        self.items[-1]["UserData"]["IsFavorite"] = False
        self.svc.confirm(dict(decision, ids=[AV,other],targets={**decision["targets"],other:key}))
        state = self.svc.status()
        self.assertEqual([r["ok"] for r in state["results"]], [True,False])
        fresh = state["preview"]
        self.assertNotEqual(fresh["token"],decision["token"])
        self.assertEqual(fresh["subscriptions"][1]["action"], "review")
        self.assertTrue(fresh["subscriptions"][0]["manual"])
        self.assertEqual(fresh["subscriptions"][1]["options"], [])
        self.assertFalse(next(r for r in self.sub.get_subscribed_av() if r["id"]==other)["jellyfin_item_id"])
        with self.assertRaises(HTTPException):
            self.svc.confirm(dict(decision, token=fresh["token"], ids=[other],targets={other:key}))

    def prepare_continuation(self):
        other, decision, key = self.two_choices()
        self.submit(decision)
        fresh = self.svc.status()["preview"]
        self.assertNotEqual(fresh["token"], decision["token"])
        self.assertEqual(fresh["expires"], self.preview["expires"])
        self.assertEqual(fresh["summary"]["tiers"], {"E":1})
        self.assertTrue(fresh["subscriptions"][0]["manual"])
        for payload in (decision, dict(decision, token=fresh["token"])):
            with self.assertRaises(HTTPException):
                self.svc.confirm(payload)
        return other, dict(action="choose", confirmed=True, token=fresh["token"], ids=[other],
                           targets={other:key})

    def test_manual_continuation_rotates_token_and_requires_an_independent_second_selection(self):
        other, payload = self.prepare_continuation()
        self.assertFalse(next(r for r in self.sub.get_subscribed_av() if r["id"]==other)["jellyfin_item_id"])
        self.submit(payload)
        self.assertNotIn("preview", self.svc.status())
        self.assertEqual(next(r for r in self.sub.get_subscribed_av() if r["id"]==other)["jellyfin_item_id"],"e"*32)

    def test_manual_continuation_rechecks_second_record_after_first_commit(self):
        other, payload = self.prepare_continuation()
        self.items[-1]["UserData"]["IsFavorite"] = False
        self.submit(payload,False)
        self.assertNotIn("preview", self.svc.status())
        self.assertFalse(next(r for r in self.sub.get_subscribed_av() if r["id"]==other)["jellyfin_item_id"])

    def test_active_task_is_never_reported_as_a_completed_preserved_task(self):
        self.items = [video(OLD)]
        task = self.post.create_task(av_id=AV,task_type="subscription",status="waiting_worker")
        self.plan("E","review")
        self.post.update_task(task["id"],status="completed")
        self.plan("D","keep")

    def test_concurrent_hash_claim_refused_even_when_jellyfin_references_differ(self):
        self.plan("B","rebind")
        proof = self.svc.plan["subscriptions"][0]["_targets"][self.item["target"]]
        self.sub.subscribe_av(dict(id="TEST-002",title="test"))
        self.sub.update_av_download("TEST-002",dict(qb_hash=HASH.upper()))
        before = self.row()
        self.assertFalse(self.sub.save_history_choice(before, "rebind", proof, self.fail))
        self.assertEqual(before,self.row())

    def test_404_only_not_403_or_search_omission(self):
        for status in (200,403,500):
            self.old_status = status
            self.plan("E","review")

    def test_reserved_or_unreadable_target_never_selectable(self):
        self.length = 7
        self.plan("E","review")
        self.length = 2000
        self.sub.subscribe_av(dict(id="TEST-002",title="test"))
        self.sub.update_av_download("TEST-002",dict(jellyfin_path=AV1))
        self.plan("E","review")

    def test_task_arriving_during_confirmation_prevents_commit(self):
        data = self.plan("B","rebind")
        before = self.row()
        self.post.create_task(av_id=AV,task_type="subscription",status="waiting_worker")
        self.submit(data,False)
        self.assertEqual(self.row(),before)

    def test_review_detects_task_aliases_without_per_title_task_queries(self):
        self.post.create_task(av_id="test001", task_type="subscription", status="waiting_worker")
        with patch.object(self.post, "tasks_for_av", side_effect=AssertionError("per-title query")):
            self.plan("E","review")

    def test_last_minute_other_subscription_binding_refused_under_lock(self):
        self.plan("B","rebind")
        chosen = self.svc.plan["subscriptions"][0]["_targets"][self.item["target"]]
        self.sub.subscribe_av(dict(id="TEST-002",title="test"))
        self.sub.update_av_download("TEST-002",dict(jellyfin_item_id=NEW))
        before = self.row()
        self.assertFalse(self.sub.save_history_choice(before, "rebind", chosen, self.fail))
        self.assertEqual(before,self.row())

    def test_candidate_changed_during_confirmation(self):
        data = self.plan("B","rebind")
        before = self.row()
        self.items[0]["UserData"]["IsFavorite"] = False
        self.submit(data,False)
        self.assertEqual(self.row(), before)

    def test_download_claims_path_after_preview(self):
        data = self.plan("B","rebind")
        before = self.row()
        self.torrents[0]["content_path"] = AV1
        self.submit(data,False)
        self.assertEqual(before,self.row())

    def test_malformed_foreign_paths_and_no_candidates(self):
        for path in ("https://example.invalid/file", "/media/trash/TEST-001.mp4",
                     "/media/study3/../TEST-001.mp4", "/media/study3/TEST-001.mp4?token=x",
                     "/media/study3/TEST-0010.mp4"):
            self.assertEqual(history_links.local_path(path, AV), "")
        for self.items in ([], [dict(video(), MediaSources=[])],
                           [video(NEW, "/media/moviemuse/library/TEST-001/TEST-001.mp4")]):
            self.plan("E","review")
