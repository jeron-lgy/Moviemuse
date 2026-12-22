"""API token checks and upload limits for both modes."""

from __future__ import annotations

import os

from fastapi import HTTPException, Header

from .compute_protocol import VERSION
from .runtime import compute_node_only, frontend_api_token, worker_id


def require_subtitle_token(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_moviemuse_protocol: str | None = Header(default=None),
    x_moviemuse_worker: str | None = Header(default=None),
) -> None:
    expected = frontend_api_token()
    if not expected and compute_node_only():
        raise HTTPException(status_code=401, detail="算力端尚未与 MovieMuse 配对")
    bearer = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
    if expected and x_api_key != expected and bearer != expected:
        raise HTTPException(status_code=401, detail="字幕 API token 不正确")
    if isinstance(x_moviemuse_protocol, str) and x_moviemuse_protocol != str(VERSION):
        raise HTTPException(status_code=409, detail="协议版本不兼容")
    if isinstance(x_moviemuse_worker, str) and x_moviemuse_worker != worker_id():
        raise HTTPException(status_code=409, detail="接收端已切换，请重新提交")


def subtitle_upload_max_bytes() -> int:
    default = 8 * 1024 ** 3
    try:
        return max(1024 ** 2, int(os.getenv("SUBTITLE_UPLOAD_MAX_BYTES", str(default))))
    except (TypeError, ValueError):
        return default
