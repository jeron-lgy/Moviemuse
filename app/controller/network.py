"""System preferences, process proxy settings and connectivity checks."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request

from .dependencies import ControllerServices
from .dmm_service import dmm
from .javdb_service import javdb
from .javlibrary_service import BASE_URL as JAVLIBRARY_BASE_URL, javlibrary


JAVLIBRARY_FLARESOLVERR_URL = os.getenv("JAVLIBRARY_FLARESOLVERR_URL", "http://127.0.0.1:8281/v1")
PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")


@dataclass
class NetworkSettings:
    services: ControllerServices

    def network_proxy_settings(self) -> dict[str, Any]:
        settings_data = self.services.system_settings().get()
        network = settings_data.get("network")
        return network if isinstance(network, dict) else {}

    def configured_proxy_url(self) -> str:
        network = self.network_proxy_settings()
        if network.get("proxy_enabled"):
            https_proxy = str(network.get("https_proxy") or "").strip()
            http_proxy = str(network.get("http_proxy") or "").strip()
            return https_proxy or http_proxy
        return str(
            os.getenv("HTTPS_PROXY")
            or os.getenv("https_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("http_proxy")
            or ""
        ).strip()

    def configured_flaresolverr_url(self) -> str:
        network = self.network_proxy_settings()
        configured = str(network.get("flaresolverr_url") or "").strip()
        if configured:
            return configured.rstrip("/")
        return str(os.getenv("JAVLIBRARY_FLARESOLVERR_URL") or JAVLIBRARY_FLARESOLVERR_URL).strip().rstrip("/")

    def apply_system_proxy_settings(self) -> None:
        network = self.network_proxy_settings()
        if network.get("proxy_enabled"):
            http_proxy = str(network.get("http_proxy") or "").strip()
            https_proxy = str(network.get("https_proxy") or http_proxy).strip()
            no_proxy = str(network.get("no_proxy") or "").strip()
            if http_proxy:
                os.environ["HTTP_PROXY"] = http_proxy
                os.environ["http_proxy"] = http_proxy
            if https_proxy:
                os.environ["HTTPS_PROXY"] = https_proxy
                os.environ["https_proxy"] = https_proxy
            if no_proxy:
                os.environ["NO_PROXY"] = no_proxy
                os.environ["no_proxy"] = no_proxy
        javdb.set_proxy_provider(lambda: self.configured_proxy_url() if self.network_proxy_settings().get("apply_to_javdb", True) else "")
        dmm.set_proxy_provider(lambda: self.configured_proxy_url() if self.network_proxy_settings().get("apply_to_javdb", True) else "")
        javlibrary.set_service_url_provider(self.configured_flaresolverr_url)

    def proxy_status_payload(self) -> dict[str, object]:
        network = self.network_proxy_settings()
        env = {key: os.getenv(key, "") for key in PROXY_ENV_KEYS}
        return {
            "settings": network,
            "env": env,
            "effective_proxy": self.configured_proxy_url(),
            "javdb_proxy_enabled": bool(network.get("apply_to_javdb", True)),
            "flaresolverr_url": self.configured_flaresolverr_url(),
            "javlibrary": javlibrary.stats(),
        }

    def api_get_system_settings(self) -> dict[str, object]:
        settings = self.services.system_settings().get()
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            from .subscriptions.trial import downloader
            qb = settings["qbittorrent"] = downloader(settings.get("qbittorrent", {}))
            for key in ("api_key", "password"):
                if qb.get(key):
                    qb[key] = "********"
        return {"settings": settings, "qb_locked": os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1"}

    async def api_update_system_settings(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="设置格式不正确")
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            # The isolated trial may only use the preconfigured downloader.
            payload.pop("qbittorrent", None)
        self.services.system_settings().update(payload)
        self.apply_system_proxy_settings()
        return {"status": "ok", **self.api_get_system_settings()}

    def api_system_proxy_status(self) -> dict[str, object]:
        return self.proxy_status_payload()

    async def api_system_proxy_test(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        test_url = str(payload.get("url") or "https://api.ipify.org?format=json").strip()
        if not test_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="测试地址必须是 http 或 https")
        self.apply_system_proxy_settings()
        try:
            with httpx.Client(timeout=12, follow_redirects=True, trust_env=True) as client:
                resp = client.get(test_url)
                resp.raise_for_status()
                text = resp.text.strip()
                return {
                    "status": "ok",
                    "url": test_url,
                    "status_code": resp.status_code,
                    "body": text[:500],
                    "proxy": self.proxy_status_payload(),
                }
        except Exception as exc:
            return {
                "status": "error",
                "url": test_url,
                "message": str(exc),
                "proxy": self.proxy_status_payload(),
            }

    def api_system_flaresolverr_test(self) -> dict[str, object]:
        self.apply_system_proxy_settings()
        service_url = self.configured_flaresolverr_url()
        if not service_url:
            return {"status": "error", "message": "FlareSolverr URL 未配置", "proxy": self.proxy_status_payload()}
        session = f"moviemuse-test-{uuid.uuid4().hex[:8]}"
        started_at = time.time()
        try:
            with httpx.Client(timeout=20, trust_env=False) as client:
                create_resp = client.post(service_url, json={"cmd": "sessions.create", "session": session})
                create_resp.raise_for_status()
                create_payload = create_resp.json()
                if create_payload.get("status") != "ok":
                    return {"status": "error", "message": str(create_payload.get("message") or create_payload), "proxy": self.proxy_status_payload()}
                try:
                    client.post(service_url, json={"cmd": "sessions.destroy", "session": session})
                except Exception:
                    pass
            javlibrary.fetch_with_flaresolverr(f"{JAVLIBRARY_BASE_URL}/cn/", retries=0, timeout_ms=120000, cooldown=0)
            elapsed = round(time.time() - started_at, 2)
            return {
                "status": "ok",
                "message": f"FlareSolverr 可用，JavLibrary 预热成功（{elapsed}s）",
                "url": service_url,
                "elapsed": elapsed,
                "proxy": self.proxy_status_payload(),
            }
        except Exception as exc:
            return {
                "status": "error",
                "message": str(exc),
                "url": service_url,
                "elapsed": round(time.time() - started_at, 2),
                "proxy": self.proxy_status_payload(),
            }

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/system-settings", self.api_get_system_settings, methods=["GET"])
        app.add_api_route("/api/system-settings", self.api_update_system_settings, methods=["POST"])
        app.add_api_route("/api/system-proxy/status", self.api_system_proxy_status, methods=["GET"])
        app.add_api_route("/api/system-proxy/test", self.api_system_proxy_test, methods=["POST"])
        app.add_api_route("/api/system-flaresolverr/test", self.api_system_flaresolverr_test, methods=["POST"])
