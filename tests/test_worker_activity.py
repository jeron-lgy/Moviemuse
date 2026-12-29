import unittest
from unittest.mock import Mock, patch

from app.worker import status


class WorkerActivities(unittest.TestCase):
    def setUp(self):
        self.done = dict(id="1", input_path="my.mp4", progress_percent=100, status="worker_done",
                         message="转码完成", finished_at=100, updated_at=100)
        self.failed = dict(self.done, id="2", status="failed", error_code="worker_output_unconfirmed",
                           error="unconfirmed")
        self.moved = dict(self.failed, id="3", publication_recheck=True)

    def test_presentation_does_not_change_recovery_or_hide_unconfirmed_writes(self):
        rows = status.build_activity_items([], [self.done, self.failed, self.moved])
        self.assertEqual([row["status"] for row in rows], ["worker_done", "failed", "unconfirmed"])
        self.assertEqual(rows[2]["status_label"], "成品待核对")
        self.assertEqual(rows[2]["error"], "")
        self.assertEqual(rows[1]["error"], "unconfirmed")
        self.assertEqual(self.moved["status"], "failed")
        self.assertEqual(self.moved["error"], "unconfirmed")

    def test_archived_warning_neither_running_failed_nor_confirmed(self):
        archived = dict(self.moved, publication_archived=True)
        row, = status.build_activity_items([], [archived])
        self.assertEqual(row["status"], "archived")
        self.assertEqual(row["error"], "")
        self.assertEqual(archived["status"], "failed")
        self.assertTrue(archived["publication_recheck"])

    def test_inspection_only_when_job_matches(self):
        inspect = dict(job_id="3", mode="sample", started_at=101, progress=.67, decoder="nvdec")
        self.assertEqual(len(status.build_activity_items([], [self.done], inspect)), 1)
        row, original = status.build_activity_items([], [self.moved], inspect)
        self.assertEqual((row["progress"], row["message"]), (67, "NVDEC 分段抽检"))
        self.assertEqual(row["status"], "running")
        self.assertEqual(original["status"], "unconfirmed")

    def test_activity_counts(self):
        for name in ("get_worker_model_service", "get_worker_gpu_runtime_service",
                     "get_worker_software_update_service", "worker_readiness_service", "worker_runtime_control",
                     "worker_build_version", "cpu_usage_percent", "memory_summary", "gpu_summary",
                     "worker_safe_concurrency_limits", "whisper_model_recommendation", "worker_id", "advertisement",
                     "load_compute_config"):
            self.enterContext(patch.object(status, name))
        status.worker_runtime_control.snapshot.return_value = {}
        status.advertisement.return_value = {}
        status.load_compute_config.return_value = {}
        self.enterContext(patch.object(status, "settings", return_value=(None, None, None)))
        self.enterContext(patch.object(status.time, "time", return_value=200))
        self.enterContext(patch.object(status, "transcode_jobs_payload",
                                       return_value=[self.done, self.moved, self.failed,
                                                     dict(self.done, id="4", status="cancelled")]))
        self.enterContext(patch.object(status.verifier, "activity", return_value=dict(
            job_id="3", mode="full", started_at=101, progress=.45, decoder="cpu")))
        service = Mock()
        service.settings.max_workers = 1
        service.settings.translation_max_workers = 2
        service.list_jobs.return_value = []
        result = status.worker_console_payload(service)
        self.assertFalse(result["compute_enabled"])
        self.assertNotIn("library_handoff", result["capabilities"])
        counts = result["counts"]
        self.assertEqual(counts["completed_today"], 1)
        self.assertEqual(counts["failed_today"], 1)
        self.assertEqual(counts["unconfirmed"], 1)
        self.assertEqual((counts["active"], counts["running"]), (1, 1))
        self.assertEqual(result["last_error"], self.failed["error"])
