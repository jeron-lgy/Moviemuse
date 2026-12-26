from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.worker.worker_update_service import WorkerSoftwareUpdateService, newer_version, version_key


class WorkerSoftwareUpdateServiceTests(unittest.TestCase):
    def test_beta_versions_are_numeric_and_channels_do_not_mix(self):
        self.assertTrue(newer_version("v3.1.0-beta.10", "v3.1.0-beta.9"))
        self.assertTrue(newer_version("v3.1.0", "v3.1.0-beta.10"))
        values = [{"version": "v3.1.0-beta.10"}, {"version": "v3.1.0-beta.9"},
                  {"version": "v3.1.1"}, {"version": "v4.0.0", "prerelease": True},
                  {"version": "v4.0.0-beta.1", "channel": "stable"},
                  {"version": "v3.2.0", "draft": True}]
        select = WorkerSoftwareUpdateService._release_payload
        self.assertEqual(select(values, "stable")["version"], "v3.1.1")
        self.assertEqual(select(values, "beta")["version"], "v3.1.0-beta.10")
        for item, channel in ((values[0], "stable"), (values[2], "beta"), (values[4], "beta"),
                              ({"version":"v3.2.0", "release_url":"file:///bad"}, "stable")):
            with self.assertRaises(ValueError):
                select(item, channel)

    def test_beta_manifest_cache_and_failure_are_isolated(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, {"MOVIEMUSE_WORKER_UPDATE_URL":"https://stable.test/updates",
                                      "MOVIEMUSE_WORKER_BETA_UPDATE_URL":"https://beta.test/updates",
                                      "GITHUB_TOKEN":"private", "MOVIEMUSE_WORKER_UPDATE_TOKEN":""}, clear=True),
              patch("app.worker.worker_update_service.httpx.Client") as client):
            cache = Path(tmp) / "updates.json"
            fake = client.return_value.__enter__.return_value.get.return_value
            fake.json.return_value = {"channel":"beta","version":"v3.1.0-beta.5","published":False}
            beta = WorkerSoftwareUpdateService("v3.1.0-beta.1", cache)
            self.assertEqual(beta.check()["version_status"], "unpublished")
            self.assertNotIn("Authorization", client.call_args.kwargs["headers"])
            fake.json.return_value = {"channel":"beta","version":"v3.1.0-beta.4","release_url":"https://beta.test/v4"}
            result = beta.check(force=True)
            self.assertTrue(result["update_available"])
            self.assertEqual(result["source_url"], "https://beta.test/updates")
            stable = WorkerSoftwareUpdateService("v3.0.1", cache).status()
            self.assertEqual(stable["version_status"], "not_checked")
            self.assertEqual(stable["source_url"], "https://stable.test/updates")
            fake.json.return_value = {"channel":"stable","version":"v4.0.0"}
            result = beta.check(force=True)
            self.assertFalse(result["update_available"])
            self.assertEqual(result["release_url"], "")

    def test_semantic_version_comparison(self) -> None:
        self.assertIsNotNone(version_key("v2.1.0"))
        self.assertTrue(newer_version("v2.2.0", "v2.1.0"))
        self.assertFalse(newer_version("v2.1.0", "v2.1.0"))
        self.assertFalse(newer_version("v2.0.9", "v2.1.0"))

    def test_release_payload_selects_highest_version(self) -> None:
        result = WorkerSoftwareUpdateService._release_payload([
            {"name": "v2.1.0"},
            {"name": "v2.3.0"},
            {"name": "v2.4.0-beta.1"},
            {"name": "not-a-version"},
        ])

        self.assertEqual(result["version"], "v2.3.0")

    def test_check_detects_update_and_reuses_cache(self) -> None:
        class FakeResponse:
            def raise_for_status(self) -> None:
                return None

            def json(self):
                return [{"name": "v2.2.0", "html_url": "https://example.test/releases/v2.2.0"}]

        class FakeClient:
            calls = 0

            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def get(self, _url: str):
                FakeClient.calls += 1
                return FakeResponse()

        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "app.worker.worker_update_service.httpx.Client", FakeClient
        ):
            service = WorkerSoftwareUpdateService("v2.1.0", Path(temp_dir) / "update.json")
            first = service.check(force=True)
            second = service.check(force=False)

        self.assertTrue(first["update_available"])
        self.assertEqual(first["latest_version"], "v2.2.0")
        self.assertEqual(second["version_status"], "update_available")
        self.assertEqual(FakeClient.calls, 1)


if __name__ == "__main__":
    unittest.main()
