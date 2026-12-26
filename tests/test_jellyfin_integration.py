from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx


class JellyfinIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="moviemuse-jellyfin-integration-"))
        os.environ["MEDIA_DIRS"] = str(self.root)
        os.environ["APP_DATA_DIR"] = str(self.root / "data")
        os.environ["TRASH_DIR"] = str(self.root / "trash")
        os.environ["SUBTITLE_BACKEND_URL"] = ""
        os.environ["SUBTITLE_API_TOKEN"] = ""
        import app.main as main

        self.main = main
        main.postprocess_service = None
        main.subscription_service = None
        main.system_settings_service = None
        main.subtitle_runtime.subtitle_service = None
        main.app_log_service = None
        with main.transcode_jobs_lock:
            main.transcode_jobs.clear()

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def failed_record(self, av_id="ABC-123"):
        self.enterContext(patch.object(self.main.get_system_settings_service(), "get", return_value={
            "jellyfin": {"url": "http://jf", "api_key": "test", "dedupe_enabled": True},
        }))
        return self.main.get_subscription_service().subscribe_av({
            "id": av_id, "download_status": "dedupe_error",
            "download_message": "Jellyfin API 返回 HTTP 401",
        })

    def test_failed_lookup_recheck_does_not_acquire_notify_or_change_other_subscriptions(self):
        from app.controller.subscription_service import SubscriptionService
        self.failed_record()
        service = self.main.get_subscription_service()
        other = service.subscribe_av({"id": "ABC-124", "download_status": "waiting_worker"})
        before = service.update_av_download("ABC-123", {"qb_hash": "old-hash", "downloaded_at": 123})
        with patch.object(self.main, "find_jellyfin_match", return_value=None) as lookup, \
                patch.object(self.main, "search_mteam", side_effect=AssertionError("no acquisition")), \
                patch.object(self.main, "send_notification_event") as send:
            check = self.main.subscription_api.api_recheck_jellyfin
            self.assertEqual(check("ABC-123")["status"], "not_found")
            self.assertEqual(check("ABC-123")["status"], "skipped")
            self.assertEqual(check("ABC-124")["status"], "skipped")
            lookup.assert_called_once()
            send.assert_not_called()
        saved = {item["id"]: item for item in SubscriptionService(self.root / "data").get_subscribed_av()}
        self.assertEqual(saved["ABC-124"], other)
        self.assertEqual(saved["ABC-123"]["qb_hash"], before["qb_hash"])
        self.assertEqual(saved["ABC-123"]["downloaded_at"], 123)
        self.assertEqual(saved["ABC-123"]["library_status"], "not_in_library")
        self.assertNotIn("401", saved["ABC-123"]["download_message"])
        self.assertFalse(saved["ABC-123"]["download_status"])
        self.assertFalse(self.main.get_postprocess_service().list_tasks())

    def test_failed_lookup_recheck_requires_success_before_clearing_error(self):
        from fastapi import HTTPException
        before = self.failed_record()
        check = self.main.subscription_api.api_recheck_jellyfin
        with patch.object(self.main, "find_jellyfin_match", side_effect=RuntimeError("Jellyfin API 返回 HTTP 401")):
            with self.assertRaises(HTTPException) as err:
                check("ABC-123")
            self.assertEqual(err.exception.status_code, 502)
        self.assertEqual(self.main.get_subscription_service().get_subscribed_av()[0], before)
        match = {"id": "item", "name": "ABC-123", "path": "/library/ABC-123.mp4"}
        with patch.object(self.main, "find_jellyfin_match", return_value=match), \
                patch.object(self.main, "send_notification_event") as notify:
            self.assertEqual(check("ABC-123")["status"], "found")
            notify.assert_not_called()
        saved = self.main.get_subscription_service().get_subscribed_av()[0]
        self.assertEqual(saved["jellyfin_item_id"], "item")
        self.assertEqual(saved["library_confirmation_source"], "recheck")
        self.assertEqual(saved["download_status"], "completed")

    def test_recheck_does_not_overwrite_concurrent_changes(self):
        self.failed_record()
        service = self.main.get_subscription_service()
        def concurrent_change(*args, **kwargs):
            service.update_av_download("ABC-123", {"download_status": "downloading"})
        with patch.object(self.main, "find_jellyfin_match", side_effect=concurrent_change):
            self.assertEqual(self.main.subscription_api.api_recheck_jellyfin("ABC-123")["status"], "skipped")
        self.assertEqual(service.get_subscribed_av()[0]["download_status"], "downloading")

    def test_recovered_miss_clears_stale_401_but_new_401_blocks_even_after_previous_check(self):
        before = self.failed_record()
        with patch.object(self.main, "find_jellyfin_match", return_value=None):
            recovered = self.main.refresh_subscription_library_status(before, include_existing=False, transition_source="baseline")
        self.assertEqual(recovered["download_status"], "")
        self.assertNotIn("401", recovered["download_message"])
        self.assertGreater(recovered["library_checked_at"], 0)
        with patch.object(self.main, "find_jellyfin_match", side_effect=RuntimeError("HTTP 401")), \
                patch.object(self.main, "search_mteam", side_effect=AssertionError("no acquisition")):
            result = self.main.download_av_from_mteam(recovered)
            self.assertEqual(result["status"], "dedupe_error")

    def test_lookup_checks_catalog_boundaries_and_rejects_malformed_success(self):
        from app.controller.jellyfin.library import find_jellyfin_matches
        replies = iter([{"Items": [
            {"Name": "ABC-1234"}, {"Name": "XABC-123"}, {"Name": "abc-123-C", "Id": "match"}
        ]}, {}])
        config = {"url": "http://jf", "api_key": "test"}
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=next(replies)))
        with patch.object(httpx, "Client", partial(httpx.Client, transport=transport)):
            rows = find_jellyfin_matches("ABC-123", "", config, raise_errors=True)
            self.assertEqual([r["id"] for r in rows], ["match"])
            with self.assertRaises(RuntimeError):
                find_jellyfin_matches("ABC-123", "", config, raise_errors=True)

    def test_subtitle_refresh_expands_collections_and_only_refreshes_the_exact_product(self):
        from app.controller.jellyfin.library import refresh_subtitle_item
        calls = []
        def respond(request):
            calls.append(request)
            if request.method == "GET":
                self.assertEqual(request.url.params.get("CollapseBoxSetItems"), "false")
                self.assertEqual(request.url.params["ParentId"], "films")
                return httpx.Response(200, json={"Items": [
                    {"Id": "seed", "Path": "/seed/A.mkv"}, {"Id": "product", "Path": "/output/A.mkv"},
                ]})
            return httpx.Response(204)
        config = {"url": "http://jf", "api_key": "test", "library_id": "films"}
        with patch.object(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(respond))):
            result = refresh_subtitle_item(config, "A", "/output/A.mkv")
        self.assertEqual(result, {"status": "ok", "item_id": "product"})
        self.assertEqual([r.url.path for r in calls], ["/Items", "/Items/product/Refresh"])
        self.assertEqual(calls[1].url.params["replaceAllMetadata"], "false")
        self.assertEqual(calls[1].url.params["replaceAllImages"], "false")

    def test_new_product_without_exact_match_keeps_normal_library_discovery(self):
        from app.controller.jellyfin.library import refresh_subtitle_item
        calls = []

        def respond(request):
            calls.append((request.method, request.url.path))
            return httpx.Response(200, json={"Items": [{"Id": "old", "Path": "/seed/A.mkv"}]})

        with patch.object(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(respond))):
            result = refresh_subtitle_item({"url": "http://jf", "api_key": "test"}, "A", "/output/A.mkv",
                                           existing_only=True)
        self.assertEqual(result["status"], "not_indexed")
        self.assertEqual(calls, [("GET", "/Items"), ("GET", "/Items")])

    def test_subtitle_refresh_never_selects_a_different_path_for_the_same_number(self):
        from app.controller.jellyfin.library import refresh_subtitle_item
        calls = []
        def respond(request):
            calls.append(request.url.path)
            if request.method == "GET":
                return httpx.Response(200, json={"Items": [{"Id": "other", "Path": "/seed/A.mkv"}]})
            return httpx.Response(204)
        with patch.object(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(respond))):
            result = refresh_subtitle_item({"url": "http://jf", "api_key": "test"}, "A", "/output/A.mkv")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(calls, ["/Items", "/Items", "/Library/Media/Updated"])

    def test_jellyfin_requests_use_mediabrowser_authorization(self) -> None:
        config = {"url": "http://jf", "api_key": " test-key ", "username": "tester", "library_id": "lib"}
        routes = {
            ("GET", "/System/Info"): {"ServerName": "Local"},
            ("GET", "/Users"): [{"Name": "tester", "Id": "user"}],
            ("GET", "/Users/user/Items"): {"Items": [{"Id": "lib", "Name": "ABF-358"}]},
            ("GET", "/Users/user/Items/item"): {"Id": "item"},
            ("POST", "/Library/Refresh"): {},
        }
        seen = set()

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers.get("Authorization"), 'MediaBrowser Token="test-key"')
            self.assertNotIn("X-Emby-Token", request.headers)
            self.assertNotIn("test-key", str(request.url))
            route = (request.method, request.url.path)
            seen.add(route)
            return httpx.Response(200, json=routes[route])

        client = partial(httpx.Client, transport=httpx.MockTransport(respond))
        with patch.object(httpx, "Client", client):
            self.assertEqual(self.main.integrations.test_jellyfin(config)["status"], "ok")
            self.assertIsNotNone(self.main.find_jellyfin_match("ABF-358", "", config))
            self.assertEqual(self.main.jellyfin.fetch_jellyfin_item("item", config)["Id"], "item")
            self.assertEqual(self.main.refresh_jellyfin_library(config)["status"], "ok")
        self.assertEqual(seen, set(routes))

    def test_user_views_supply_libraries_when_collection_folders_are_empty(self):
        from app.controller.jellyfin.library import get_jellyfin_libraries
        def respond(request):
            if request.url.path == "/Users":
                return httpx.Response(200, json=[{"Name": "tester", "Id": "user"}])
            if request.url.path == "/Users/user/Items":
                return httpx.Response(200, json={"Items": []})
            self.assertEqual(request.url.path, "/Users/user/Views")
            self.assertNotIn("IncludeItemTypes", request.url.params)
            return httpx.Response(200, json={"Items": [{"Id": "lib", "Name": "Films", "CollectionType": "movies"}]})

        with patch.object(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(respond))):
            libraries = get_jellyfin_libraries({"url": "http://jf", "api_key": "dummy", "username": "tester"})
        self.assertEqual(libraries, [{"id": "lib", "name": "Films", "type": "movies"}])

    def test_resolve_jellyfin_media_prefers_matching_media_source(self) -> None:
        request = self.main.JellyfinIntegrationRequest(item_id="item-1", media_source_id="source-b", title="ABF-358")
        item = {
            "Id": "item-1",
            "Name": "Ignored",
            "MediaSources": [
                {"Id": "source-a", "Path": "/media/A.mkv", "Size": 10},
                {
                    "Id": "source-b",
                    "Path": "/media/ABF-358.mkv",
                    "Size": 20,
                    "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080}],
                },
            ],
        }

        with patch.object(self.main.jellyfin, "jellyfin_config", return_value={"url": "http://jf", "api_key": "key"}), \
            patch.object(self.main.jellyfin, "fetch_jellyfin_item", return_value=item):
            media = self.main.resolve_jellyfin_media(request)

        self.assertEqual(media["path"], "/media/ABF-358.mkv")
        self.assertEqual(media["media_source_id"], "source-b")
        self.assertEqual(media["resolution"], "1920x1080")

    def test_resolve_jellyfin_media_uses_subscription_db_before_api(self) -> None:
        self.main.get_subscription_service().subscribe_av({
            "id": "SNOS-250",
            "title": "known title",
            "status": "in_library",
            "jellyfin_item_id": "jf-known",
            "jellyfin_item_name": "SNOS-250",
            "jellyfin_path": "/media/downloads/SNOS-250.mp4",
        })
        request = self.main.JellyfinIntegrationRequest(item_id="jf-known", title="SNOS-250")

        with patch.object(self.main.jellyfin, "fetch_jellyfin_item", side_effect=AssertionError("Jellyfin API should not be called")):
            media = self.main.resolve_jellyfin_media(request)

        self.assertEqual(media["source"], "subscription_db")
        self.assertEqual(media["matched_by"], "item_id")
        self.assertEqual(media["path"], "/media/downloads/SNOS-250.mp4")
        self.assertEqual(media["av_id"], "SNOS-250")

    def test_transcode_integration_uses_postprocess_output_settings(self) -> None:
        video = self.root / "ABF-358.mkv"
        video.write_text("sample", encoding="utf-8")
        self.main.get_postprocess_service().update_settings({
            "output_dir": str(self.root / "encoded"),
            "target_codec": "h265",
            "target_encoder": "libx265",
            "preset": "ultrafast",
        })

        with patch.object(self.main, "create_transcode_job", return_value={"id": "job-1", "status": "queued"}):
            result = self.main.submit_jellyfin_transcode_job({
                "item_id": "item-1",
                "title": "ABF-358",
                "path": str(video),
            })

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["job_id"], "job-1")
        self.assertIn(str(self.root / "encoded" / "ABF-358"), result["output_path"])


if __name__ == "__main__":
    unittest.main()
