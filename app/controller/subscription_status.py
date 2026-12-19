"""Public subscription state and display rules."""

from __future__ import annotations

from typing import Any


def subscription_is_in_library(av: dict[str, Any]) -> bool:
    library_status = str(av.get("library_status") or "").lower()
    legacy_status = str(av.get("status") or "").lower()
    has_confirmation = bool(av.get("library_confirmed_at") or av.get("jellyfin_item_id"))
    return has_confirmation and (library_status == "in_library" or legacy_status == "in_library")


def subscription_display_status(av: dict[str, Any]) -> str:
    wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
    if str(wash.get("status") or "").lower() in {"requested", "downloading", "error"}:
        return "washing"
    if subscription_is_in_library(av):
        return "in_library"
    return "subscribing"


def subscription_needs_attention(av: dict[str, Any]) -> bool:
    wash = av.get("wash") if isinstance(av.get("wash"), dict) else {}
    return (
        str(av.get("download_status") or "").lower() in {"error", "dedupe_error", "conflict", "failed"}
        or str(wash.get("status") or "").lower() == "error"
    )


def subscription_api_record(av: dict[str, Any]) -> dict[str, Any]:
    payload = dict(av)
    payload["display_status"] = subscription_display_status(av)
    payload["needs_attention"] = subscription_needs_attention(av)
    return payload
