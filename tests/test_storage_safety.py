"""Failure injection for worker receipts and explicit file review. No external media."""
import io
import threading
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.shared import sqlite_snapshots
from app.shared import transcode as worker
from app.shared import transcode_storage as storage
from app.shared.compute_api import register_compute_routes
from app.shared.transcode_output import staging_path


class StorageSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "data"
        self.media = self.root / "media"
        self.media.mkdir()
        self.input = self.media / "source.mkv"
        self.input.write_bytes(b"source")
        self.output = self.media / "final.mkv"
        self.temporary = staging_path(self.output)
        self.enterContext(patch.dict(os.environ, APP_DATA_DIR=str(self.data), MEDIA_DIRS=str(self.media),
                                     COMPUTE_ALLOWED_MEDIA_DIRS=str(self.media), TRANSCODE_MIN_FREE_MB="100",
                                     TRANSCODE_DATA_MIN_FREE_MB="16"))
        for key, value in (("_store", None), ("transcode_jobs", {}), ("_last_checkpoint", {}),
                           ("_storage_unavailable", False), ("_executing", set()), ("_transcode_processes", {})):
            self.enterContext(patch.object(worker, key, value))
        self.payload = dict(job_id="job", task_id="task", input_path=str(self.input), output_path=str(self.output))
        self.callback = Mock()

    def create(self):
        return worker.create_transcode_job(self.payload, on_local_result=self.callback, start=False)

    def restart(self):
        worker._store = None
        return worker.initialize_transcode_jobs()

    def failed_stage(self):
        self.create()
        self.temporary.write_bytes(b"unfinished")
        worker.set_transcode_job("job", status="failed", temporary_path=str(self.temporary), finished_at=123)
        report = worker.transcode_storage_report()
        row, = report["artifacts"]
        self.assertTrue(row["can_clean"])
        self.assertEqual(report["temporary_bytes"], len(b"unfinished"))
        return dict(action="clean", job_id="job", task_id="task", artifact_id=row["artifact_id"],
                    stamp=row["temporary"]["stamp"], confirmed=True)

    def test_existing_terminal_rows_migrate_as_read_only_without_prior_identity(self):
        self.data.mkdir()
        self.temporary.write_bytes(b"residual")
        old = dict(self.payload, id="job", status="failed", temporary_path=str(self.temporary))
        with closing(sqlite3.connect(self.data / "transcode_jobs.sqlite3")) as db, db:
            db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
            db.execute("INSERT INTO jobs VALUES (?,?)", ("job", json.dumps(old)))
        self.restart()
        self.restart()
        row, = worker.transcode_storage_report()["artifacts"]
        self.assertEqual(row["temporary"]["state"], "present")
        self.assertFalse(row["can_clean"])

    def test_rotation_skips_two_damaged_generations_and_remembers_restore_source(self):
        self.create()
        worker.set_transcode_job("job", status="running")
        worker.cancel_transcode_job("job", "task")
        store = worker._store
        files = sqlite_snapshots.generations(store.path)
        self.assertEqual(store.health["backup_count"], 3)
        self.assertEqual([p.is_file() for p in files], [True] * 3)
        for path in (store.path, *files[:2]):
            path.write_bytes(b"damaged")
        with self.assertLogs("app.shared.transcode_store"):
            restored = self.restart()
        self.assertEqual(restored.health["restored_from"], files[2].name)
        self.assertEqual(self.restart().health["restored_from"], files[2].name)
        self.assertFalse(restored.health["history_complete"])
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "worker_interrupted")
        self.assertEqual(len(list(self.data.glob("*.corrupt"))), 3)

    def test_missing_primary_skips_snapshot_with_wrong_schema(self):
        self.create()
        worker.cancel_transcode_job("job", "task")
        store = worker._store
        store.path.unlink()
        store.backup.unlink()
        with closing(sqlite3.connect(store.backup)) as db:
            db.execute("CREATE TABLE unrelated(id TEXT)")
        with self.assertLogs("app.shared.transcode_store"):
            restored = self.restart()
        self.assertEqual(restored.health["restored_from"], "transcode_jobs.backup.2.sqlite3")
        self.assertEqual(worker.transcode_job_snapshot("job")["status"], "failed")

    def test_reservation_check_is_atomic_across_concurrent_folders(self):
        self.data.mkdir()
        folder = self.media / "second"
        folder.mkdir()
        barrier = threading.Barrier(2)
        mib = 1024 ** 2

        def submit(output):
            with storage.SpaceReservation(40 * mib) as claim:
                try:
                    storage.check_space(output, self.data, reservation=claim)
                    result = "accepted"
                except storage.StorageError as exc:
                    result = exc.code
                barrier.wait(timeout=3)
                return result

        with patch.object(storage.shutil, "disk_usage", return_value=Mock(free=170 * mib)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(submit, [self.output, folder / "other.mp4"]))
            self.assertCountEqual(results, ["accepted", "disk_space_low"])
            self.assertEqual(storage.volume_status(self.media)["reserved_bytes"], 0)

    def test_bytes_already_written_are_not_counted_twice(self):
        self.data.mkdir()
        mib = 1024 ** 2
        free = Mock(free=100 * mib + 1000)
        with (storage.SpaceReservation(1000) as claim,
              patch.object(storage.shutil, "disk_usage", return_value=free)):
            storage.check_space(self.output, self.data, reservation=claim)
            self.temporary.write_bytes(b"x" * 700)
            free.free -= 700
            storage.check_space(self.output, self.data, reservation=claim, staged=self.temporary)
            self.assertEqual(storage.volume_status(self.media)["reserved_bytes"], 300)
            with self.assertRaises(storage.StorageError):
                storage.check_space(self.output, self.data, required_bytes=1)
            storage.check_space(self.output, self.data, reservation=claim, finished=True)
            self.assertEqual(storage.volume_status(self.media)["reserved_bytes"], 0)

    def test_estimate_blocks_before_spawn_and_releases_on_exception(self):
        self.create()
        self.input.write_bytes(b"x" * 100)
        with patch.dict(os.environ, TRANSCODE_ESTIMATE_PERCENT="125"):
            self.assertEqual(storage.estimate_output_bytes(self.input), 125)
            with (patch.object(storage.shutil, "disk_usage", return_value=Mock(free=100 * 1024 ** 2 + 124)),
                  patch.object(worker, "_launch_ffmpeg") as launch):
                worker.run_transcode_job_background("job", self.callback)
            launch.assert_not_called()
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "disk_space_low")
        self.assertEqual(storage.volume_status(self.media)["reserved_bytes"], 0)
        worker.create_transcode_job({**self.payload, "job_id": "other"}, on_local_result=self.callback, start=False)
        with patch.object(worker, "probe_video_duration", side_effect=RuntimeError("probe failed")):
            worker.run_transcode_job_background("other", self.callback)
        self.assertEqual(storage.volume_status(self.media)["reserved_bytes"], 0)

    def test_separate_volumes_and_input_unavailable(self):
        self.data.mkdir()
        other = self.root / "other"
        other.mkdir()
        free = Mock(free=100 * 1024 ** 2 + 100)
        with (storage.SpaceReservation(100) as claim,
              patch.object(storage.shutil, "disk_usage", return_value=free),
              patch.object(storage, "_volume_key", side_effect=lambda path: str(path))):
            storage.check_space(self.output, self.data, reservation=claim)
            storage.check_space(other / "other.mkv", self.data, required_bytes=100)
            with self.assertRaises(storage.StorageError):
                storage.check_space(self.output, self.data, required_bytes=1)
        self.create()
        self.input.unlink()
        with patch.object(worker, "_launch_ffmpeg") as launch:
            worker.run_transcode_job_background("job", self.callback)
        launch.assert_not_called()
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "input_unavailable")

    def test_corrupt_db_restores_validated_snapshot_and_preserves_original(self):
        self.create()
        self.temporary.write_bytes(b"in progress")
        worker.set_transcode_job("job", status="running", temporary_path=str(self.temporary))
        worker._store.path.write_bytes(b"damaged file" * 100)
        with self.assertLogs("app.shared.transcode_store", level="WARNING"):
            store = self.restart()
        self.assertEqual(store.health["status"], "restored")
        self.assertEqual((self.data / store.health["quarantine"]).read_bytes(), b"damaged file" * 100)
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "worker_interrupted")
        self.assertFalse(self.restart().health["history_complete"])
        self.assertEqual(worker.transcode_storage_report()["artifacts"][0]["id"], "job")

    def test_corrupt_backup_never_used_as_live_db(self):
        self.create()
        worker._store.path.write_bytes(b"bad primary" * 100)
        worker._store.backup.write_bytes(b"bad backup" * 100)
        with self.assertLogs("app.shared.transcode_store", level="WARNING"):
            store = self.restart()
        self.assertEqual(store.health["status"], "rebuilt")
        self.assertFalse(worker.transcode_inventory()["storage"]["history_complete"])
        self.assertEqual(worker.transcode_jobs_payload(), [])
        self.assertEqual(self.create()["status"], "queued")

    def test_locked_db_is_not_replaced_and_registration_recovers(self):
        self.create()
        original = worker._store.path
        worker._store = None
        with closing(sqlite3.connect(original)) as other:
            other.execute("BEGIN EXCLUSIVE")
            with self.assertLogs("app.shared.transcode", level="ERROR"):
                worker.start_transcode_storage()
            self.assertEqual(worker.transcode_inventory()["storage"]["status"], "unavailable")
            self.assertFalse(list(self.data.glob("*.corrupt")))
            with self.assertRaises(HTTPException) as error:
                self.create()
            self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.create()["error_code"], "worker_interrupted")
        self.assertEqual(worker.transcode_inventory()["storage"]["status"], "ok")

    def test_runtime_corruption_recovers_only_after_active_execution_leaves(self):
        self.create()
        worker.cancel_transcode_job("job", "task")
        worker._store.path.write_bytes(b"broken database" * 12)
        with self.assertRaises(HTTPException):
            worker.transcode_storage_report()
        worker._executing.add("job")
        with self.assertRaises(HTTPException):
            worker.transcode_storage_report()
        self.assertFalse(list(self.data.glob("*.corrupt")))
        worker._executing.remove("job")
        with self.assertLogs("app.shared.transcode_store", level="WARNING"):
            report = worker.transcode_storage_report()
        self.assertEqual(report["database"]["status"], "restored")
        self.assertEqual(worker.transcode_job_snapshot("job")["status"], "cancelled")

    def test_backup_replace_failure_does_not_break_live_db_or_old_snapshot(self):
        self.create()
        before = worker._store.backup.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("full")), self.assertLogs("app.shared.transcode_store"):
            worker.cancel_transcode_job("job", "task")
        self.assertEqual(worker._store.backup.read_bytes(), before)
        self.assertFalse(worker._store.health["backup_ok"])
        self.restart()
        self.assertEqual(worker.transcode_job_snapshot("job")["status"], "cancelled")

    def test_disk_reserves_apply_to_both_volumes_and_local_copy_size(self):
        self.data.mkdir()
        for free in ((99, 100), (100, 15)):
            with patch.object(storage.shutil, "disk_usage", side_effect=[Mock(free=n * 1024 ** 2) for n in free]):
                with self.assertRaises(storage.StorageError) as low:
                    storage.check_space(self.output, self.data)
                self.assertEqual(low.exception.code, "disk_space_low")
        with patch.object(storage.shutil, "disk_usage", return_value=Mock(free=100 * 1024 ** 2)):
            storage.check_space(self.output, self.data)
            with self.assertRaises(storage.StorageError):
                storage.check_space(self.output, self.data, required_bytes=1)

    def test_unavailable_volume_blocks_launch_and_reports_failure(self):
        self.create()
        with (patch.object(storage.shutil, "disk_usage", side_effect=OSError("offline")),
              patch.object(worker, "_launch_ffmpeg") as launch):
            worker.run_transcode_job_background("job", self.callback)
        launch.assert_not_called()
        self.assertEqual(self.callback.call_args.args[1]["error_code"], "disk_unavailable")
        self.restart()
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "disk_unavailable")

    def test_disk_full_while_encoding_stops_child_and_keeps_partial(self):
        self.create()
        process = Mock(stderr=None)
        process.poll.side_effect = lambda: 1 if process.terminate.called else None

        def launch(command):
            Path(command[-1]).write_bytes(b"incomplete")
            return process

        clock = Mock(wraps=time)
        clock.monotonic.side_effect = iter(range(0, 200, 10))
        with (patch.object(worker, "_launch_ffmpeg", side_effect=launch),
              patch.object(worker, "check_space", side_effect=[None, storage.StorageError("disk_space_low", "full")]),
              patch.object(worker, "probe_video_duration", return_value=20), patch.object(worker, "time", clock)):
            worker.run_transcode_job_background("job", self.callback)
        process.terminate.assert_called_once()
        self.assertFalse(self.output.exists())
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "disk_space_low")
        self.assertEqual(worker.transcode_storage_report()["temporary_bytes"], len(b"incomplete"))

    def test_space_lost_before_publish_preserves_staged_file(self):
        self.create()
        def launch(command):
            Path(command[-1]).write_bytes(b"x" * 5000)
            return Mock(stderr=io.BytesIO(), wait=Mock(return_value=0), poll=Mock(return_value=0))
        probe = {"format": {"duration": 20}, "streams": [
            {"codec_type": "video", "codec_name": "av1", "width": 200, "height": 100}]}
        with (patch.object(worker, "_launch_ffmpeg", side_effect=launch),
              patch.object(worker, "check_space", side_effect=[None, storage.StorageError("disk_space_low", "full")]),
              patch.object(worker, "probe_video_duration", return_value=20),
              patch.object(worker, "run_ffprobe", return_value=probe)):
            worker.run_transcode_job_background("job", self.callback)
        self.assertFalse(self.output.exists())
        self.assertEqual(worker.transcode_job_snapshot("job")["error_code"], "disk_space_low")
        self.assertEqual(worker.transcode_storage_report()["temporary_bytes"], 5000)

    def test_clean_needs_confirmation_and_survives_history_eviction(self):
        payload = self.failed_stage()
        for change in ({"confirmed": False}, {"job_id": "wrong"}, {"task_id": "other"},
                       {"artifact_id": str(self.input)}, {"stamp": "stale"}):
            with self.assertRaises(HTTPException):
                worker.manage_transcode_artifact({**payload, **change})
        worker._store.save({"id": "another", "output_path": "unused", "status": "cancelled"}, {"job"})
        self.restart()
        self.assertNotIn("job", worker.transcode_jobs)
        other = staging_path(self.output)
        other.write_bytes(b"unrelated")
        self.assertEqual(worker.manage_transcode_artifact(payload)["status"], "cleaned")
        self.assertFalse(self.temporary.exists())
        self.assertEqual(self.input.read_bytes(), b"source")
        self.assertEqual(other.read_bytes(), b"unrelated")
        self.assertFalse(worker.transcode_storage_report()["artifacts"])

    def test_replaced_in_use_or_outside_files_cannot_be_cleaned(self):
        payload = self.failed_stage()
        with patch.dict(worker._transcode_processes, {"job": Mock()}), self.assertRaises(HTTPException):
            worker.manage_transcode_artifact(payload)
        with patch.dict(os.environ, COMPUTE_ALLOWED_MEDIA_DIRS=str(self.data)), self.assertRaises(HTTPException):
            worker.manage_transcode_artifact(payload)
        self.temporary.write_bytes(b"replaced")
        row, = worker.transcode_storage_report()["artifacts"]
        self.assertFalse(row["can_clean"])
        with self.assertRaises(HTTPException):
            worker.manage_transcode_artifact({**payload, "stamp": row["temporary"]["stamp"]})
        self.assertEqual(self.temporary.read_bytes(), b"replaced")

    def test_later_retry_product_is_not_classified_as_failed_attempt_output(self):
        payload = self.failed_stage()
        self.output.write_bytes(b"success")
        row, = worker.transcode_storage_report()["artifacts"]
        self.assertEqual(row["output"]["state"], "missing")
        worker.manage_transcode_artifact(payload)
        self.assertEqual(self.output.read_bytes(), b"success")
        self.assertFalse(worker.transcode_storage_report()["artifacts"])

    def test_hardlinked_partial_is_protected(self):
        payload = self.failed_stage()
        try:
            os.link(self.temporary, self.media / "second.mkv")
        except OSError:
            self.skipTest("filesystem has no hard links")
        with self.assertRaises(HTTPException):
            worker.manage_transcode_artifact(payload)
        self.assertTrue(self.temporary.is_file())

    def test_final_is_never_a_cleanup_target_and_keep_does_not_activate(self):
        self.output.write_bytes(b"old")
        payload = self.failed_stage()
        report = worker.transcode_storage_report()
        row, = report["artifacts"]
        final = {**payload, "stamp": row["output"]["stamp"]}
        with self.assertRaises(HTTPException):
            worker.manage_transcode_artifact(final)
        worker.manage_transcode_artifact(payload)
        self.assertFalse(worker.manage_transcode_artifact({**final, "action": "verify"})["ok"])
        worker.manage_transcode_artifact({**final, "action": "keep"})
        self.assertEqual(self.output.read_bytes(), b"old")
        self.assertEqual(worker.transcode_job_snapshot("job")["status"], "failed")
        self.assertFalse(worker.transcode_storage_report()["artifacts"])

    def test_storage_worker_routes_require_pairing_and_refuse_controller_mode(self):
        api = FastAPI()
        register_compute_routes(api, get_subtitle_service=Mock(), save_local_compute_settings=Mock(),
                                update_transcode_settings=Mock(), create_transcode_job=Mock(),
                                require_worker_compute_enabled=Mock())
        client = self.enterContext(TestClient(api))
        endpoint = "/api/transcode/storage"
        payload = self.failed_stage()
        with patch.dict(os.environ, COMPUTE_NODE_ONLY="1", SUBTITLE_API_TOKEN="test-only"):
            self.assertEqual(client.get(endpoint).status_code, 401)
            self.assertEqual(client.post(endpoint, json=payload).status_code, 401)
            self.assertEqual(client.get(endpoint, headers={"X-API-Key": "test-only"}).status_code, 200)
        with patch.dict(os.environ, COMPUTE_NODE_ONLY="0", SUBTITLE_API_TOKEN=""):
            self.assertEqual(client.post(endpoint, json=payload).status_code, 401)
        with patch.dict(os.environ, COMPUTE_NODE_ONLY="0", SUBTITLE_API_TOKEN="test-only"):
            self.assertEqual(client.post(endpoint, json=payload, headers={"X-API-Key": "test-only"}).status_code, 404)
        self.assertTrue(self.temporary.exists())
