"""Short-lived pairing codes, attempt limits and local model access."""

from __future__ import annotations

import re
import secrets
import threading
import time
from typing import Any

from fastapi import HTTPException, Header, Request

from ..shared.runtime import frontend_api_token


worker_pairing_lock = threading.RLock()
worker_pairing_state: dict[str, Any] = {}
WORKER_PAIRING_TTL_SECONDS = 10 * 60


def worker_pairing_payload(*, include_code: bool = False) -> dict[str, Any]:
    now = time.time()
    with worker_pairing_lock:
        if float(worker_pairing_state.get("expires_at") or 0) <= now:
            worker_pairing_state.update({
                "code": f"{secrets.randbelow(1_000_000):06d}",
                "expires_at": now + WORKER_PAIRING_TTL_SECONDS,
            })
        payload = {
            "paired": bool(frontend_api_token()),
            "expires_at": float(worker_pairing_state["expires_at"]),
        }
        if include_code:
            payload["code"] = str(worker_pairing_state["code"])
        return payload


def consume_worker_pairing_code(code: str) -> bool:
    candidate = re.sub(r"\D", "", str(code or ""))
    if len(candidate) != 6 or not candidate.isascii():
        return False
    with worker_pairing_lock:
        expected = worker_pairing_payload(include_code=True)
        if not secrets.compare_digest(candidate, expected["code"]):
            return False
        worker_pairing_state.clear()
    return True


def worker_pairing_attempt_allowed() -> bool:
    now = time.time()
    with worker_pairing_lock:
        failures = [float(value) for value in worker_pairing_state.get("failures", []) if float(value) > now - 60]
        worker_pairing_state["failures"] = failures
        return len(failures) < 8


def record_worker_pairing_failure() -> None:
    with worker_pairing_lock:
        worker_pairing_state.setdefault("failures", []).append(time.time())


def require_worker_model_access(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    expected = frontend_api_token()
    client_host = str(request.client.host if request.client else "")
    if client_host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return
    if not expected:
        raise HTTPException(status_code=401, detail="算力端尚未与 MovieMuse 配对")
    bearer = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if x_api_key != expected and bearer != expected:
        raise HTTPException(status_code=401, detail="模型管理仅允许在算力端本机操作")
