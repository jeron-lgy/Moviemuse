"""Temporary SQLite and fake playback streams. Never touches a real queue."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.controller.postprocess_service import PostprocessService
from app.controller.postprocessing.task_center import TaskCenter
from app.controller.subscription_service import SubscriptionService
from app.controller.subscriptions import history_audit as audit
from app.controller.subscription_status import present_subscription


class CleanupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.post = PostprocessService(root)
        self.sub = SubscriptionService(root)
        self.services, self.worker = Mock(), Mock()
        self.services.postprocess.return_value = self.post
        self.services.subscriptions.return_value = self.sub
        self.worker.backend_url.return_value = "http://worker"
        self.worker.subtitle_jobs.return_value = {"jobs": []}
        self.worker.status.return_value = {"compute_enabled": False}
        self.center = TaskCenter(self.services, self.worker)
        self.enterContext(patch.object(audit.resident, "jobs", return_value=[]))

    def task(self, number, status="waiting_worker", **data):
        return self.post.create_task(av_id=number, task_type="subscription", status=status, data=data)

    def test_focus_is_exact_across_groups_and_never_expands_selection(self):
        target = self.task("TEST-101", "completed")
        self.task("TEST-101", "waiting_worker")
        for i in range(24):
            self.task(f"TEST-{i:03d}")
        focus = "postprocess:" + target["id"]
        result = self.center.api_task_center(focus=focus)
        self.assertEqual([i["raw"]["id"] for i in result["items"]], [target["id"]])
        self.assertEqual(result["counts"]["history"], 1)
        self.assertEqual(len(self.center.api_task_center(focus="av:TEST-101")["items"]), 2)
        self.assertEqual(len(self.center.api_task_center(focus=focus, selection=True)["selection"]), 1)
        self.assertEqual(self.center.api_task_center(focus=focus + "-missing")["items"], [])
        with self.assertRaises(HTTPException):
            self.center.api_task_center(focus="invalid")

    def test_subtitle_focus_and_file_fallback(self):
        from app.controller.media_links import key_for
        path = "/media/TEST-101.mp4"
        self.worker.subtitle_jobs.return_value = {"jobs": [
            dict(id="first", status="completed", video_path=path, updated_at=1),
            dict(id="second", status="running", video_path=path, updated_at=2),
            dict(id="third", status="running", video_path="/media/TEST-102.mp4", updated_at=3)]}
        self.assertEqual(self.center.api_task_center(focus="subtitle:first")["items"][0]["raw"]["id"], "first")
        focused = self.center.api_task_center(focus="files:" + key_for(path))
        self.assertEqual([row["raw"]["id"] for row in focused["items"]], ["second"])

    def test_snapshot_does_not_expand_and_pause_is_reversible(self):
        for i in range(31):
            self.task(f"TEST-{i:03d}")
        result = self.center.api_task_center(selection=True, origin="subscription")["selection"]
        self.assertEqual(len(result), 31)
        self.assertEqual(len(self.center.api_task_center(page=2)["items"]), 11)
        self.assertEqual(self.center.api_task_center(origin="external_qb")["counts"]["current"], 0)
        self.post.update_task(result[0]["rawId"], status="transcoding")
        self.task("LATE-123")

        def apply(action, entries):
            body = [dict(id=e["rawId"], version=e["version"], status=e["status"]) for e in entries]
            return self.center.api_task_decision(dict(action=action, confirmed=True, items=body))["results"]

        with self.assertRaises(HTTPException):
            apply("pause", [result[1], result[1]])
        self.assertEqual(sum(r["outcome"] == "accepted" for r in apply("pause", result)), 30)
        self.assertEqual(self.center.api_task_center()["counts"]["current"], 2)
        paused = self.center.api_task_center(scope="paused", selection=True)["selection"]
        self.assertEqual(len(paused), 30)
        apply("archive", paused)
        archived = self.center.api_task_center(scope="history", category="archived", selection=True)["selection"]
        self.assertEqual(len(archived), 30)
        apply("restore", archived)
        apply("restore", self.center.api_task_center(scope="paused", selection=True)["selection"])
        self.assertEqual(self.center.api_task_center()["counts"]["current"], 32)
        self.assertFalse(self.worker.post.called)

    def test_only_requested_tasks_dispatch_and_pause_cancels_the_intent(self):
        from app.controller.subscriptions.standard_queue import StandardQueue
        queue = StandardQueue(self.services, Mock(), self.worker, Mock(), Mock(), Mock())
        self.task("TEST-123")
        self.task("TEST-234")
        self.assertIsNone(self.post.next_manual_run())
        def apply(action):
            item = self.center.api_task_center(selection=True)["selection"][0]
            ref = dict(id=item["rawId"], status=item["status"], version=item["version"])
            outcome = self.center.api_task_decision(dict(action=action, confirmed=True, items=[ref]))
            self.assertEqual(outcome["results"][0]["outcome"], "accepted")
        with patch.object(audit.resident, "production", return_value=True):
            apply("run")
            request = self.post.next_manual_run()
            self.assertIsNotNone(request)
            with patch("app.controller.worker_results.worker_accepting", return_value=False):
                queue.dispatch_requested(*request)
                queue.dispatch.assert_not_called()
            with patch("app.controller.worker_results.worker_accepting", return_value=True):
                queue.dispatch_requested(*request)
                queue.dispatch.assert_called_once_with(request[0], expected_version=request[1])
                apply("pause")
                self.assertIsNone(self.post.next_manual_run())
                queue.dispatch_requested(*request)
                self.assertEqual(queue.dispatch.call_count, 1)

    def test_join_uses_id_not_title(self):
        self.task("TEST-123", "completed", subtitle_job_id="child")
        self.worker.subtitle_jobs.return_value = {"jobs": [
            dict(id="child", status="completed", video_path="TEST-123.mp4"),
            dict(id="separate", status="completed", video_path="TEST-123-C.mp4")]}
        items = self.center.api_task_center(scope="history")["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual({x["raw"]["id"] for x in items if x["source_type"] == "subtitle"}, {"separate"})

    def fixture(self):
        row = dict(id="TEST-123", jellyfin_item_id="a"*32, jellyfin_path="/media/study3/TEST-123.mp4",
                   status="in_library", library_status="in_library", download_status="completed")
        with self.post._connect() as c:
            c.execute("INSERT INTO subscription_av(id,data,updated_at) VALUES(?,?,1)", (row["id"],json.dumps(row)))
        self.task("TEST-123")
        self.enterContext(patch.object(audit, "file_stamp", return_value=[128,42]))
        self.enterContext(patch.object(audit.history_links, "available", return_value=True))
        return row

    def assess(self, row):
        source = dict(Id="a"*32, Path=row["jellyfin_path"], Size=128,
                      MediaStreams=[dict(Type="Video", Codec="av1"), dict(Type="Subtitle", Language="chi")])
        stored = dict(Id=source["Id"], Path=source["Path"], MediaSources=[source])
        with self.post._connect() as conn:
            ctx = audit.Context(conn)
        return audit.assess(ctx, row, stored, dict(id=row["id"], action="review", qb="missing"), Mock())

    def test_own_paths_and_missing_torrent_are_not_playback_conflicts(self):
        row = self.fixture()
        t = self.post.list_tasks()[0]
        self.post.update_task(t["id"], input_path=row["jellyfin_path"])
        item = self.assess(row)
        self.assertEqual(item["audit_code"], "ok")
        self.assertFalse(item["needs_subtitle"])
        self.assertFalse(item["needs_transcode"])
        for _ in range(2):
            self.assertTrue(audit.persist(self.post,[item],[item])[0]["ok"])
        with self.post._connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM history_reviews").fetchone()[0], 1)
            self.assertEqual(json.loads(c.execute("SELECT data FROM subscription_av").fetchone()[0]), row)
        receipt = PostprocessService(self.post.db_file.parent).history_audits()[row["id"]]
        present_subscription(row, finding=audit.presentation(receipt))
        self.assertEqual(row["presentation"]["key"], "library")
        self.assertEqual(row["presentation"]["download_evidence"], "missing")
        self.post.update_task(t["id"], status="transcoding")
        self.assertEqual(self.post.history_audits()[row["id"]]["code"], "unknown")
        self.assertFalse(audit.persist(self.post,[item],[item])[0]["ok"])

    def test_derivative_requires_task_pair_and_duration_not_just_the_number(self):
        row = self.fixture()
        task = self.post.list_tasks()[0]
        path = "/media/processed/TEST-123/result.mp4"
        self.post.update_task(task["id"], status="completed", input_path=row["jellyfin_path"], output_path=path)
        with self.post._connect() as c:
            c.execute("""INSERT INTO media_versions(id,av_id,path,source_type,status,created_at)
                         VALUES('1','TEST-123',?,'test','active',0)""", (path,))
            ctx = audit.Context(c)
        source = dict(Id="b"*32, Path=path, Size=128, MediaStreams=[dict(Type="Video", Codec="av1")])
        hits = [dict(Id="b"*32, MediaSources=[source], RunTimeTicks=400000000)]
        args = (ctx, row["id"], row["jellyfin_path"], dict(RunTimeTicks=400000000), [path], hits, Mock())
        self.assertEqual(audit.derivative(*args)["path"], path)
        source["RunTimeTicks"] = 500000000
        self.assertIsNone(audit.derivative(*args))
        source["RunTimeTicks"] = 400000000
        self.assertIsNone(audit.derivative(ctx, row["id"], "/media/other.mp4", *args[3:]))
        ctx.captions[path] = dict(path=str(Path(path).with_suffix(".srt")), file_size=128, mtime=0.0)
        self.assertIsNotNone(audit.validated_caption(ctx, path))
        ctx.captions[path]["file_size"] = 129
        self.assertIsNone(audit.validated_caption(ctx, path))

    def test_foreign_owner_stays_in_review(self):
        row = self.fixture()
        other = self.task("TEST-999")
        self.post.update_task(other["id"], input_path=row["jellyfin_path"])
        self.assertEqual(self.assess(row)["audit_code"], "owner")

    def test_active_version_mismatch_and_changed_file(self):
        row = self.fixture()
        with self.post._connect() as c:
            c.execute("""INSERT INTO media_versions(id,av_id,path,source_type,status,created_at)
                         VALUES('1','TEST-123','/other.mp4','test','active',0)""")
        item = self.assess(row)
        self.assertEqual(item["audit_code"], "version")
        self.assertEqual(item["action"], "review")
        with patch.object(audit, "file_stamp", return_value=None):
            self.assertFalse(audit.persist(self.post,[item],[item])[0]["ok"])
            self.assertEqual(self.assess(row)["audit_code"], "missing")
