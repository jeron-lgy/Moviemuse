"""Exercise the application wiring without a real worker or external services."""

import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.controller.auth import CONSOLE_SESSION_COOKIE, ConsoleAuth, console_password_hash
from app.controller.lifecycle import ApplicationLifecycle
from app.controller.messaging.delivery import NotificationDelivery
from app.controller.messaging.log_events import LogEvents
from app.controller.metadata.cache import MetadataCache
from app.shared.subtitle_runtime import SubtitleRuntime


class ApplicationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("app.controller.lifecycle.prepare_controller", return_value=None))
        self.catalog = self.enterContext(patch("app.controller.lifecycle.javdb"))
        self.library = self.enterContext(patch("app.controller.lifecycle.javlibrary"))
        self.started = threading.Event()
        self.stop = threading.Event()
        self.runtime = SubtitleRuntime()
        self.lifecycle = ApplicationLifecycle(
            network=Mock(), compute_config=Mock(), subtitle_runtime=self.runtime,
            stop_event=self.stop, poll=self.poll, services=Mock(),
        )
        self.app = FastAPI(lifespan=self.lifecycle.lifespan)

    def poll(self):
        self.started.set()
        self.stop.wait(5)

    @patch("app.controller.lifecycle.compute_node_only", return_value=False)
    def test_console_starts_each_poller_once_and_stops_without_loading_models(self, _):
        catalog_started = threading.Event()

        def catalog_poll():
            catalog_started.set()
            self.stop.wait(5)

        self.lifecycle.catalog_poll = catalog_poll
        recovery_started = threading.Event()

        def recovery_poll():
            recovery_started.set()
            self.stop.wait(5)

        self.lifecycle.recovery_poll = recovery_poll
        with patch("app.shared.subtitle_runtime.SubtitleService") as engine:
            with TestClient(self.app):
                self.assertTrue(self.started.wait(2))
                self.assertTrue(catalog_started.wait(2))
                self.assertTrue(recovery_started.wait(2))
                recovery = self.lifecycle.recovery_thread
                thread = self.lifecycle.subscription_poll_thread
                catalog = self.lifecycle.catalog_poll_thread
                self.assertIsNot(thread, catalog)
                self.lifecycle.start_subscription_polling()
                self.assertIs(self.lifecycle.subscription_poll_thread, thread)
                self.assertIs(self.lifecycle.catalog_poll_thread, catalog)
                self.assertIs(self.lifecycle.recovery_thread, recovery)
            engine.assert_not_called()
        self.assertIsNone(self.lifecycle.catalog_poll_thread)
        self.assertTrue(self.stop.is_set())
        self.assertFalse(thread.is_alive())
        self.assertFalse(recovery.is_alive())
        self.assertIsNone(self.lifecycle.recovery_thread)
        self.assertIsNone(self.lifecycle.subscription_poll_thread)
        self.catalog.close.assert_called_once()
        self.library.close.assert_called_once()

    @patch("app.controller.lifecycle.compute_node_only", return_value=True)
    def test_worker_loads_and_releases_engine_without_catalog_or_polling(self, _):
        catalog_poll = self.lifecycle.catalog_poll = Mock()
        self.lifecycle.recovery_poll = Mock()
        with (
            patch("app.shared.subtitle_runtime.settings", return_value=([], None, None)),
            patch("app.shared.subtitle_runtime.load_subtitle_settings"),
            patch("app.shared.subtitle_runtime.SubtitleService") as engine,
        ):
            with TestClient(self.app):
                self.assertIs(self.runtime.subtitle_service, engine.return_value)
                self.assertIsNone(self.lifecycle.subscription_poll_thread)
            engine.return_value.close.assert_called_once()
        self.assertIsNone(self.runtime.subtitle_service)
        self.lifecycle.network.apply_system_proxy_settings.assert_not_called()
        self.catalog.start.assert_not_called()
        catalog_poll.assert_not_called()
        self.lifecycle.recovery_poll.assert_not_called()
        self.library.close.assert_not_called()
        self.catalog.close.assert_not_called()

    def test_busy_subtitle_engine_survives_failed_close(self):
        engine = Mock()
        engine.close.side_effect = [False, True]
        self.runtime.subtitle_service = engine
        self.assertFalse(self.runtime.close(timeout=1))
        self.assertIs(self.runtime.get_subtitle_service(), engine)
        self.assertTrue(self.runtime.close(timeout=1))
        self.assertIsNone(self.runtime.subtitle_service)


class ConsoleServiceTests(unittest.TestCase):
    def test_session_cookie_controls_access_until_logout_or_expiry(self):
        services = Mock()
        services.system_settings.return_value.auth.return_value = {
            "username": "tester", "password_hash": console_password_hash("test-only"),
        }
        sessions = {}
        self.enterContext(patch("app.controller.auth.console_sessions", sessions))
        auth = ConsoleAuth(services)
        app = FastAPI()
        app.middleware("http")(auth.console_auth_middleware)
        auth.register_routes(app)
        app.add_api_route("/api/private", lambda: {"ok": True})
        login = {"username": "tester", "password": "test-only"}
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/private").status_code, 401)
            self.assertEqual(client.post("/api/auth/login", json=login).status_code, 200)
            self.assertEqual(client.get("/api/private").status_code, 200)
            token = client.cookies[CONSOLE_SESSION_COOKIE]
            client.post("/api/auth/logout")
            self.assertNotIn(token, sessions)
            self.assertEqual(client.get("/api/private").status_code, 401)
            client.post("/api/auth/login", json=login)
            sessions[client.cookies[CONSOLE_SESSION_COOKIE]]["created_at"] = 0
            self.assertEqual(client.get("/api/private").status_code, 401)
            self.assertFalse(sessions)

    def test_log_delivery_deduplicates_and_does_not_reenter_on_notification_logs(self):
        services = Mock()
        services.system_settings.return_value.get.return_value = {
            "notifications": {
                "events": {"task_failed": True}, "channels": [{"enabled": True, "id": "test"}],
            },
        }
        delivery = NotificationDelivery(services)
        events = LogEvents(logs=Mock(), notify=Mock(wraps=delivery.send_notification_event))
        services.log = events.app_log
        with (
            patch("app.controller.notifications.notification_dedupe", {}),
            patch("app.controller.messaging.delivery.send_notification_channel_message",
                  return_value={"status": "ok"}) as send,
        ):
            for _ in range(2):
                events.app_log("error", "download", "failed", {
                    "stage": "download_error", "error": "timeout", "av_id": "TEST-001",
                })
        self.assertEqual(events.notify.call_count, 2)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["event_key"], "task_failed")
        self.assertEqual(events.logs.return_value.write.call_count, 3)

    def test_unlisted_notification_event_is_skipped_even_with_legacy_settings(self):
        services = Mock()
        services.system_settings.return_value.get.return_value = {
            "notifications": {
                "events": {"torrent_sent": True}, "channels": [{"enabled": True, "id": "test"}],
            },
        }
        with patch("app.controller.messaging.delivery.send_notification_channel_message") as send:
            result = NotificationDelivery(services).send_notification_event("torrent_sent")
        self.assertEqual(result["reason"], "event_disabled")
        send.assert_not_called()

    def test_failed_metadata_fetch_returns_stale_value_without_overwriting_it(self):
        services = Mock()
        store = services.subscriptions.return_value
        store.get_metadata_cache.side_effect = [None, {"id": "TEST-001"}]
        fetch = Mock(side_effect=TimeoutError)
        result = MetadataCache(services).cached_metadata("listing", "test", 60, fetch)
        self.assertEqual(result, {"id": "TEST-001"})
        store.get_metadata_cache.assert_called_with("listing", "test", allow_stale=True)
        store.set_metadata_cache.assert_not_called()
