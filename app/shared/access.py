"""API token checks and upload limits for both modes."""

from __future__ import annotations

import os

from fastapi import HTTPException, Header

from .runtime import compute_node_only, frontend_api_token


def require_subtitle_token(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    expected = frontend_api_token()
    if not expected:
        if compute_node_only():
            raise HTTPException(status_code=401, detail="算力端尚未与 MovieMuse 配对")
        return
    bearer = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
    if x_api_key != expected and bearer != expected:
        raise HTTPException(status_code=401, detail="字幕 API token 不正确")


def subtitle_upload_max_bytes() -> int:
    default = 8 * 1024 ** 3
    try:
        return max(1024 ** 2, int(os.getenv("SUBTITLE_UPLOAD_MAX_BYTES", str(default))))
    except (TypeError, ValueError):
        return default
