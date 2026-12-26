import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from app.controller.integrations import IntegrationAPI
from app.controller.javlibrary_service import JavLibraryService, RetryableFetchError
from app.controller.jellyfin.library import refresh_jellyfin_library
from app.controller.jellyfin.repair import JellyfinRepair
from app.controller.mteam_service import download_mteam_torrent, search_mteam
from app.controller.postprocess_service import PostprocessService
from app.controller.subscription_service import SubscriptionService
from app.controller.subscriptions.api import SubscriptionAPI
from devtools.subscription_preview import seed


class SubscriptionPreviewTests(unittest.TestCase):
    def test_preview_does_not_retry_failing_secondary_source_for_each_movie(self):
        service = JavLibraryService()
        with patch.dict(os.environ, MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"), patch.object(
            service, "_ensure_session", side_effect=RetryableFetchError("HTTP 500")
        ) as lookup, patch.object(service, "_backoff") as backoff:
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    service.fetch_with_flaresolverr("https://example.test")
            lookup.assert_called_once()
            backoff.assert_not_called()

    def test_seed_only_copies_subscription_data_and_retains_development_login(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, dev, output = root / "old", root / "dev", root / "output"
        for folder, number in [(old, "REAL-001"), (dev, "DEMO-001")]:
            subs = SubscriptionService(folder)
            subs.subscribe_av({"id": number, "title": "sample"})
            subs.update_settings({"poll_enabled": True})
            PostprocessService(folder).update_settings({"worker_auto_run": True})
        (old / "system_settings.json").write_text(json.dumps({
            "network": {}, "mteam": {"mode": "api"}, "jellyfin": {}, "auth": {"username": "old"},
            "qbittorrent": {"url": "http://example.test"},
        }))
        (dev / "system_settings.json").write_text(json.dumps({"auth": {"username": "dev"}}))
        seed(old, dev, output)
        settings = json.loads((output / "system_settings.json").read_bytes())
        self.assertEqual(settings["auth"]["username"], "dev")
        self.assertNotIn("qbittorrent", settings)
        self.assertTrue(SubscriptionService(output).is_av_subscribed("REAL-001"))
        self.assertTrue(SubscriptionService(dev).is_av_subscribed("DEMO-001"))
        self.assertFalse(SubscriptionService(output).get_settings()["poll_enabled"])
        self.assertFalse(PostprocessService(output).get_settings()["worker_auto_run"])
        self.assertTrue(SubscriptionService(old).get_settings()["poll_enabled"])
        with self.assertRaises(RuntimeError):
            seed(old, output, root / "second")

    def test_saved_records_only_fill_empty_searches(self):
        services = Mock()
        services.subscriptions.return_value.get_subscribed_actresses.return_value = [
            {"id": "1", "name": "Alice", "latest_cover": "poster"}]
        search = Mock(return_value=[])
        api = SubscriptionAPI(**{key: Mock() for key in SubscriptionAPI.__annotations__} |
                              {"services": services, "cached_subscription_search": search,
                               "javdb_source_enabled": lambda: False,
                               "subscribed_avs_with_global_filter": lambda _: [{"id": "EX-123", "actresses": ["Alice"]}],
                               "subscription_avs_for_actress": lambda *args, **kwargs: []})
        self.assertEqual(api.api_search_subscriptions("alice", "actress")["results"][0]["cover"], "poster")
        self.assertTrue(api.api_search_subscriptions("ex123")["local_fallback"])
        self.assertFalse(api.api_search_subscriptions("ex124")["results"])
        self.assertTrue(api.api_get_actress_avs("1")["local_fallback"])
        search.return_value = [{"id": "live"}]
        self.assertEqual(api.api_search_subscriptions("Alice", "actress")["results"], search.return_value)

    def test_mteam_connection_and_empty_results_are_distinct(self):
        settings = {"mteam": {"enabled": True, "mode": "api"}}
        services = Mock()
        services.system_settings.return_value.get.return_value = settings
        api = IntegrationAPI(services, Mock(), Mock())
        for payload, expected in [
            ({"code": "0", "message": "SUCCESS", "data": {"data": []}}, "ok"),
            ({"code": 401, "data": []}, "error"),
            ({}, "error"),
        ]:
            with self.subTest(payload=payload), patch("app.controller.mteam_service.httpx.Client") as client:
                client.return_value.__enter__.return_value.post.return_value.json.return_value = payload
                self.assertEqual(api.api_test_integration("mteam")["status"], expected)
                if expected == "ok":
                    self.assertIn("没有返回", search_mteam("test", settings)["message"])

    def test_signed_feed_does_not_appear_in_errors(self):
        url = "https://example.test/feed?sign=private"
        with patch("app.controller.mteam_service.httpx.Client") as client:
            client.return_value.__enter__.return_value.get.return_value = httpx.Response(
                403, request=httpx.Request("GET", url))
            result = search_mteam("test", {"mteam": {"enabled": True, "rss_url": url}})
            self.assertIn("403", result["message"])
            self.assertNotIn("private", result["message"])

    def test_preview_blocks_torrent_and_jellyfin_writes_before_http(self):
        with patch.dict(os.environ, MOVIEMUSE_SUBSCRIPTION_PREVIEW="1"), patch("httpx.Client") as client:
            config = {"url": "https://example.test", "api_key": "dummy"}
            api = IntegrationAPI(Mock(), Mock(), Mock())
            self.assertEqual(asyncio.run(api.api_download_mteam(Mock()))["status"], "skipped")
            with self.assertRaises(ValueError):
                download_mteam_torrent("1", {})
            self.assertEqual(refresh_jellyfin_library(config)["status"], "skipped")
            self.assertEqual(JellyfinRepair.refresh_jellyfin_item_metadata(None, "1", config)["status"], "skipped")
            client.assert_not_called()
