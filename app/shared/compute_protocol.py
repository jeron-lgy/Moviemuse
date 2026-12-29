"""Wire compatibility for the console and compute node. Independent of release tags."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

VERSION = 1
CAPABILITIES = (
    "worker_id", "output_sha256", "transcode_cancel", "isolated_subtitle_repair",
    "storage_review", "space_reservations", "snapshot_rotation", "av1_full_decode", "av1_smart_decode",
    "library_handoff", "history_review", "history_review_v2",
)


def advertisement() -> dict[str, Any]:
    return {"protocol_version": VERSION, "protocol_min_version": VERSION, "capabilities": list(CAPABILITIES)}


def incompatibility(status: dict[str, Any], capability: str = "") -> str:
    if not any(key in status for key in ("protocol_version", "protocol_min_version", "capabilities")):
        return ""  # Pre-negotiation releases use their original feature flags.
    highest = status.get("protocol_version")
    lowest = status.get("protocol_min_version", highest)
    if type(lowest) is not int or type(highest) is not int or not 1 <= lowest <= VERSION <= highest:
        return "两端协议版本不兼容，请升级 MovieMuse 或接收端"
    capabilities = status.get("capabilities")
    if (not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities)
            or not isinstance(status.get("worker_id"), str) or not status["worker_id"].strip()
            or not {"worker_id", "output_sha256", "transcode_cancel"}.issubset(capabilities)):
        return "接收端协议缺少设备身份、成品摘要或转码取消支持，请升级接收端"
    if capability and capability not in capabilities:
        return f"接收端未声明所需能力 {capability}，请升级接收端"
    return ""


def negotiate(status: dict[str, Any], capability: str = "") -> dict[str, int]:
    error = incompatibility(status, capability)
    if error:
        raise HTTPException(status_code=409, detail=error)
    return {"protocol_version": VERSION} if "protocol_version" in status else {}


def valid_version(payload: dict[str, Any], expected: int | None = None) -> bool:
    if "protocol_version" not in payload:
        return not expected
    value = payload["protocol_version"]
    return type(value) is int and value == VERSION and (not expected or value == expected)


def require_version(payload: dict[str, Any]) -> None:
    if not valid_version(payload):
        raise HTTPException(status_code=409, detail="不支持该请求的协议版本，请核对两端版本")
