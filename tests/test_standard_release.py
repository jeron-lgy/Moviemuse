"""Release-entry tests without qB, media or a paired Worker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.controller.subscriptions import resident, trial
from app.controller.subscriptions.standard_queue import StandardQueue
from app.worker.worker_service import WorkerRuntimeControl


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, MOVIEMUSE_STANDARD="1", MOVIEMUSE_INSTANCE_ID="release",
                                     MOVIEMUSE_SUBSCRIPTION_PREVIEW="0", COMPUTE_NODE_ONLY="0",
                                     APP_DATA_DIR=str(self.root), MOVIEMUSE_WORKER_ID=""))
        self.enterContext(patch.object(trial, "ROOT", self.root / ".single-trial"))

    def test_official_entry_without_dev_server(self):
        code = """
import json
from app.main import app, standard_queue, controller_services, subscription_api
from app.controller.subscriptions import resident, release_policy
routes = list(app.openapi()['paths'])
payload = subscription_api.api_get_subscribed_av()
print(json.dumps([bool(standard_queue), '/api/subscriptions/standard/wash' in routes,
                  len([x for x in routes if '/standard/' in x or '/standard-' in x]),
                  payload['single_trial']['resident'], release_policy.load()['settings']['automatic'],
                  controller_services.subscriptions().get_settings()['poll_enabled']]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, check=True, timeout=60)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), [True, True, 10, True, False, False])

    def test_standard_settings_and_pinned_service(self):
        services = Mock()
        services.system_settings().get.return_value = {
            "qbittorrent": dict(url="http://qb/", api_key="local"),
            "jellyfin": dict(url="http://jf", username="test", library_id="library", dedupe_enabled=True, api_key="local")}
        flags = dict(download_dir="/media/moviemuse/downloads", output_dir="/media/moviemuse/processing/transcode",
                     auto_transcode_enabled=True, auto_subtitle_enabled=True, target_codec="av1", worker_auto_run=False,
                     external_qb_adopt_enabled=False, external_qb_trash_source_enabled=False)
        services.postprocess().get_settings.return_value = flags
        state = trial.available_state()
        trial.check_settings(services, state)
        self.assertEqual(state["qb_url"], "http://qb")
        self.assertTrue(state["run"].startswith("mmstd-"))
        self.assertTrue(trial.standard_tags_match(state["run"], state))
        state.update(phase="checking", av="AB-123")
        resident.save(state)
        qb = trial.download_config(services, state, dict(av_id=state["av"], task_type="subscription"))
        self.assertEqual(qb["tags"], "")
        self.assertEqual(qb["save_path"], "/media/moviemuse/downloads/" + state["run"])
        self.assertEqual(len(resident.jobs()), 1)
        for flag in ("worker_auto_run", "external_qb_adopt_enabled", "external_qb_trash_source_enabled"):
            with patch.dict(flags, {flag: True}), self.assertRaises(ValueError):
                trial.check_settings(services, state)
        services.system_settings().get.return_value["qbittorrent"]["url"] = "http://other"
        with self.assertRaises(ValueError):
            trial.check_settings(services, state)

    def test_acceptance_suppresses_scans_and_cleanup(self):
        resident.set_auto(True)
        queue = StandardQueue(*[Mock() for _ in range(6)])
        queue.maintenance = queue.run = Mock()
        with patch.dict(os.environ, MOVIEMUSE_ACCEPTANCE="1"):
            queue.tick()
        queue.run.assert_not_called()
        queue.maintenance.tick.assert_not_called()
        self.assertTrue(resident.automatic())

    def test_migration_review_lasts_only_until_an_explicit_recheck(self):
        trial.ROOT.mkdir()
        row = dict(id="TEST-123", jellyfin_item_id="old", jellyfin_path="/old.mp4",
                   library_status="in_library", library_checked_at=10)
        (trial.ROOT / "migration-findings.json").write_text(json.dumps(
            {row["id"]: dict(item="old", path="/old.mp4", checked=10, reason="verify")}))
        services = Mock()
        services.postprocess.return_value.history_audits.return_value = {}
        trial.subscription_view(services, [row])
        self.assertEqual(row["presentation"]["key"], "review")
        row["library_checked_at"] += 1
        trial.subscription_view(services, [row])
        self.assertEqual(row["presentation"]["key"], "library")

    def test_unnumbered_history_is_not_a_global_reservation(self):
        from app.controller.postprocess_service import PostprocessService

        post = PostprocessService(self.root)
        post.create_task(av_id="", task_type="external_qb", status="ignored")
        linked = post.create_task(av_id="", task_type="external_qb", status="completed")
        post.update_task(linked["id"], input_path="/media/downloads/TEST-123.mp4")
        self.assertEqual(post.tasks_for_av("TEST-456"), [])
        self.assertEqual([t["id"] for t in post.tasks_for_av("TEST-123")], [linked["id"]])

    def test_pause_survives_upgrades(self):
        WorkerRuntimeControl(self.root).set_enabled(False)
        after = WorkerRuntimeControl(self.root)
        with self.assertRaises(RuntimeError):
            after.require_enabled()
        after.set_enabled(True)
        WorkerRuntimeControl(self.root).require_enabled()
