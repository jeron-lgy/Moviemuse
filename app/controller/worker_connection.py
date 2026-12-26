"""Discover and pair receiving clients from the MovieMuse controller."""

from __future__ import annotations

import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request

from ..shared.compute_settings import (
    SECRET_PLACEHOLDER,
    console_public_url,
    invalid_public_url,
    redact_secret_response,
)


def worker_discovery_network(host: str) -> ipaddress.IPv4Network:
    candidate = str(host or "").strip()
    if not candidate:
        candidate = str(urlparse(console_public_url()).hostname or "")
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        try:
            address = ipaddress.ip_address(socket.gethostbyname(candidate))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="无法确定局域网地址，请手动填写算力端地址") from exc
    if not isinstance(address, ipaddress.IPv4Address) or not (address.is_private or address.is_loopback):
        raise HTTPException(status_code=400, detail="自动发现仅支持局域网 IPv4 地址")
    # Windows accepts every address in 127.0.0.0/8 as loopback. Scanning a
    # loopback /24 would therefore report the same local Worker 254 times.
    prefix = 32 if address.is_loopback else 24
    return ipaddress.ip_network(f"{address}/{prefix}", strict=False)


def probe_worker_discovery(address: ipaddress.IPv4Address, port: int) -> dict[str, Any] | None:
    url = f"http://{address}:{port}"
    try:
        with httpx.Client(timeout=httpx.Timeout(0.8), trust_env=False) as client:
            response = client.get(f"{url}/api/worker/discovery")
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("service") != "moviemuse-worker":
        return None
    return {**payload, "ip": str(address), "url": url}


def register_connection_routes(
    app: FastAPI,
    *,
    save_console_compute_config: Callable[..., Any],
    subtitle_backend_status: Callable[[], dict[str, Any]],
    sync_remote_compute_settings: Callable[..., Any],
) -> None:
    @app.get("/api/subtitle/discovery")
    def api_discover_subtitle_workers(host: str = "", port: int = 18181) -> dict[str, Any]:
        if port < 1 or port > 65535:
            raise HTTPException(status_code=400, detail="端口范围不正确")
        network = worker_discovery_network(host)
        workers: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=48, thread_name_prefix="worker-discovery") as executor:
            futures = {executor.submit(probe_worker_discovery, address, port): address for address in network.hosts()}
            for future in as_completed(futures):
                result = future.result()
                if result:
                    workers.append(result)
        workers.sort(key=lambda item: tuple(int(part) for part in str(item["ip"]).split(".")))
        return {"status": "ok", "network": str(network), "workers": workers}

    @app.post("/api/subtitle/pair")
    async def api_pair_subtitle_worker(request: Request) -> dict[str, Any]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="配对信息格式不正确")
        worker_url = str(payload.get("worker_url") or "").strip().rstrip("/")
        parsed = urlparse(worker_url)
        try:
            worker_ip = ipaddress.ip_address(str(parsed.hostname or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="算力端地址必须使用局域网 IP") from exc
        if parsed.scheme != "http" or not (worker_ip.is_private or worker_ip.is_loopback):
            raise HTTPException(status_code=400, detail="配对仅支持局域网 HTTP 算力端")
        requested_controller_url = str(payload.get("controller_url") or "").strip().rstrip("/")
        if requested_controller_url:
            controller_parsed = urlparse(requested_controller_url)
            if controller_parsed.scheme not in {"http", "https"} or invalid_public_url(requested_controller_url):
                raise HTTPException(status_code=400, detail="MovieMuse 回调地址格式不正确")
        controller_url = requested_controller_url or console_public_url()
        pair_payload = {
            "pairing_code": str(payload.get("pairing_code") or ""),
            "controller_url": controller_url,
        }
        try:
            with httpx.Client(timeout=8, trust_env=False) as client:
                response = client.post(f"{worker_url}/api/worker/pair", json=pair_payload)
                response.raise_for_status()
                paired = response.json()
        except httpx.HTTPStatusError as exc:
            try:
                detail = str(exc.response.json().get("detail") or exc.response.text)
            except (ValueError, AttributeError):
                detail = exc.response.text
            raise HTTPException(status_code=exc.response.status_code, detail=f"算力端配对失败：{detail}") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"无法连接算力端：{exc}") from exc
        token = str(paired.get("token") or "") if isinstance(paired, dict) else ""
        if not token:
            raise HTTPException(status_code=502, detail="算力端没有返回配对凭据")
        save_console_compute_config({
            "subtitle_backend_url": worker_url,
            "subtitle_backend_token": token,
            **({"console_public_url": controller_url} if requested_controller_url else {}),
        })
        remote_settings: dict[str, Any] | None = None
        sync_warning = ""
        try:
            remote_settings = sync_remote_compute_settings()
        except HTTPException as exc:
            sync_warning = f"配对凭据已保存，但控制端配置暂未同步：{exc.detail}"
        return {
            "status": "ok",
            "settings_synced": remote_settings is not None,
            "sync_warning": sync_warning,
            "connection": {
                "subtitle_backend_url": worker_url,
                "subtitle_backend_token": SECRET_PLACEHOLDER,
            },
            "worker": paired.get("worker", {}),
            "remote_settings": redact_secret_response(remote_settings),
            "backend_status": subtitle_backend_status(),
        }
