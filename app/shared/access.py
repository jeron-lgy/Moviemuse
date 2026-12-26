"""API token checks and upload limits for both modes."""

from __future__ import annotations

import os
import secrets

from fastapi import HTTPException, Header, Request

from .compute_protocol import VERSION
from .runtime import compute_node_only, frontend_api_token, worker_id


def api_credentials(request: Request) -> tuple[str, str]:
    authorization = request.headers.get("authorization", "")
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    return request.headers.get("x-api-key", ""), bearer


def require_subtitle_token(
    request: Request,
    x_moviemuse_protocol: str | None = Header(default=None),
    x_moviemuse_worker: str | None = Header(default=None),
) -> None:
    worker = compute_node_only()
    if worker or not getattr(request.state, "console_authenticated", False):
        expected = frontend_api_token()
        if not expected or not any(secrets.compare_digest(value.encode(), expected.encode())
                                   for value in api_credentials(request) if value):
            detail = "算力端尚未与 MovieMuse 配对" if worker and not expected else "请登录或提供有效 API Token"
            raise HTTPException(status_code=401, detail=detail)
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
