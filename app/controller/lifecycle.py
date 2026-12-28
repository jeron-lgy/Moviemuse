"""Start only the required services and stop them within the shutdown budget."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Callable

from fastapi import FastAPI

from ..shared.compute_settings import ComputeConfig
from ..shared.runtime import compute_node_only, settings
from ..shared.transcode import start_transcode_storage
from ..shared.subtitle_runtime import SubtitleRuntime
from .dependencies import ControllerServices
from .javdb_service import javdb
from .javlibrary_service import javlibrary
from .network import NetworkSettings
from .upgrade import prepare_controller


@dataclass
class ApplicationLifecycle:
    network: NetworkSettings
    compute_config: ComputeConfig
    subtitle_runtime: SubtitleRuntime
    stop_event: threading.Event
    poll: Callable[[], None]
    services: ControllerServices
    subscription_poll_thread: threading.Thread | None = None
    review: dict | None = None
    catalog_poll: Callable[[], None] | None = None
    catalog_poll_thread: threading.Thread | None = None
    recovery_poll: Callable[[], None] | None = None
    recovery_thread: threading.Thread | None = None

    def start_subscription_polling(self) -> None:
        if not compute_node_only() and self.subscription_poll_thread is None:
            self.review = prepare_controller(settings()[2], self.services)
            if self.review is not None:
                self.services.system_settings()
                print("[MovieMuse] 升级安全模式，已暂停任务与外部连接。请登录控制台核对。", flush=True)
                return
        if not compute_node_only():
            self.network.apply_system_proxy_settings()
        self.compute_config.migrate_compute_config_ownership()
        start_transcode_storage()
        if compute_node_only():
            self.subtitle_runtime.get_subtitle_service()
            return
        javdb.start()
        if self.subscription_poll_thread is None or not self.subscription_poll_thread.is_alive():
            self.stop_event.clear()
            self.subscription_poll_thread = threading.Thread(target=self.poll, name="subscription-poll", daemon=True)
            self.subscription_poll_thread.start()
        if self.catalog_poll and (self.catalog_poll_thread is None or not self.catalog_poll_thread.is_alive()):
            self.catalog_poll_thread = threading.Thread(target=self.catalog_poll, name="catalog-poll", daemon=True)
            self.catalog_poll_thread.start()
        if self.recovery_poll and (self.recovery_thread is None or not self.recovery_thread.is_alive()):
            self.recovery_thread = threading.Thread(target=self.recovery_poll, name="library-recovery", daemon=True)
            self.recovery_thread.start()

    def stop_subscription_polling(self) -> None:
        started_at = time.monotonic()
        timeout = max(3.0, float(os.getenv("MOVIEMUSE_SHUTDOWN_TIMEOUT_SECONDS", "12")))
        self.stop_event.set()
        deadline = started_at + min(5.0, timeout)
        for thread in (self.subscription_poll_thread, self.catalog_poll_thread, self.recovery_thread):
            if thread and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self.subscription_poll_thread and not self.subscription_poll_thread.is_alive():
            self.subscription_poll_thread = None
        if self.catalog_poll_thread and not self.catalog_poll_thread.is_alive():
            self.catalog_poll_thread = None
        if self.recovery_thread and not self.recovery_thread.is_alive():
            self.recovery_thread = None
        poll_stopped = not any((self.subscription_poll_thread, self.catalog_poll_thread, self.recovery_thread))

        javlibrary_closed = True
        javdb_closed = True
        if not compute_node_only():
            remaining = max(0.1, timeout - (time.monotonic() - started_at))
            javlibrary_closed = javlibrary.close(timeout_ms=max(1000, min(3000, int(remaining * 1000))))
            remaining = max(0.1, timeout - (time.monotonic() - started_at))
            javdb_closed = javdb.close(timeout=min(5.0, remaining))
        remaining = max(0.1, timeout - (time.monotonic() - started_at))
        subtitle_closed = self.subtitle_runtime.close(timeout=min(5.0, remaining))
        self.services.log("info", "lifecycle", "MovieMuse shutdown cleanup completed", {
            "stage": "application_shutdown_cleanup",
            "elapsed": round(time.monotonic() - started_at, 3),
            "poll_stopped": poll_stopped,
            "javlibrary_closed": javlibrary_closed,
            "javdb_closed": javdb_closed,
            "subtitle_closed": subtitle_closed,
        })

    @asynccontextmanager
    async def lifespan(self, app: FastAPI) -> AsyncIterator[None]:
        self.start_subscription_polling()
        app.state.upgrade_review = self.review
        try:
            yield
        finally:
            app.state.upgrade_review = None
            if self.review is None:
                self.stop_subscription_polling()
