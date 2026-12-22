"""Associate each execution attempt with its node, independently of pairing changes."""

from __future__ import annotations

import hashlib
from typing import Any

from ..shared.compute_protocol import incompatibility, valid_version
from .dependencies import ComputeGateway


def _endpoint(url: str) -> str:
    # Older receivers have no device ID. Do not store a URL containing credentials.
    return hashlib.sha256(str(url).rstrip("/").encode()).hexdigest() if url else ""


def binding(url: str, status: dict[str, Any], *, subtitle: bool = False) -> dict[str, Any]:
    prefix = "subtitle_" if subtitle else ""
    device = status.get("worker_id") if isinstance(status, dict) else ""
    return {prefix + "worker_id": device or "", prefix + "worker_remote": bool(url),
            prefix + "worker_endpoint": _endpoint(url)}


def matches_node(task: dict[str, Any], compute: ComputeGateway, status: dict[str, Any], *,
                 subtitle: bool = False) -> bool:
    data = task["data"]
    if isinstance(status, dict) and (incompatibility(status) or (
            not subtitle and data.get("worker_protocol") and not status.get("protocol_version"))):
        return False
    prefix = "subtitle_" if subtitle else ""
    url = compute.backend_url()
    if data.get(prefix + "worker_remote", bool(url)) != bool(url):
        return False
    expected = data.get(prefix + "worker_id")
    if expected:
        return isinstance(status, dict) and status.get("worker_id") == expected
    endpoint = data.get(prefix + "worker_endpoint")
    reported_url = status.get("backend_url") if isinstance(status, dict) else ""
    return not endpoint or (endpoint == _endpoint(url) and endpoint == _endpoint(reported_url or url))


def matches_receipt(task: dict[str, Any], payload: dict[str, Any], *, subtitle: bool = False) -> bool:
    expected = (task.get("data") or {}).get("subtitle_worker_id" if subtitle else "worker_id")
    version = None if subtitle else (task.get("data") or {}).get("worker_protocol")
    return valid_version(payload, version) and (not expected or payload.get("worker_id") == expected)
