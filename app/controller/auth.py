"""Console login sessions and HTTP access checks."""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ..shared.runtime import compute_node_only
from .dependencies import ControllerServices


console_sessions: dict[str, dict[str, Any]] = {}
console_sessions_lock = threading.RLock()
CONSOLE_SESSION_MAX_ENTRIES = max(10, int(os.getenv("CONSOLE_SESSION_MAX_ENTRIES", "256")))
CONSOLE_SESSION_COOKIE = "moviemuse_session"
CONSOLE_SESSION_TTL = 7 * 24 * 60 * 60

CONSOLE_AUTH_OPEN_PREFIXES = (
    "/api/auth",
    "/api/subtitle/jobs",
    "/api/subtitle/upload",
    "/api/subtitle/node",
    "/api/subtitle/translate",
    "/api/transcode",
    "/api/compute",
    "/api/worker",
    "/api/integrations/jellyfin",
    "/static",
    "/assets",
    "/worker",
    "/worker-assets",
    "/docs",
    "/openapi.json",
)

CONSOLE_AUTH_OPEN_EXACT = {"/api/v1/message"}

CONSOLE_AUTH_LEGACY_WRITE_EXACT = {
    "/scan/run",
    "/scan/subtitles",
    "/terminal/settings",
    "/subtitles/backend/settings",
    "/subtitles/connection",
    "/subtitles/jobs",
    "/preview",
    "/move",
    "/move/jobs",
}


def console_auth_required_path(path: str) -> bool:
    if path in CONSOLE_AUTH_OPEN_EXACT:
        return False
    if any(path == prefix or path.startswith(prefix + "/") for prefix in CONSOLE_AUTH_OPEN_PREFIXES):
        return False
    if path.startswith("/api/postprocess/tasks/") and path.endswith("/worker-done"):
        return False
    if path in CONSOLE_AUTH_LEGACY_WRITE_EXACT:
        return True
    if path.startswith("/subtitles/batches/") and path.endswith("/submit"):
        return True
    return path.startswith("/api/")


def console_password_hash(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def create_console_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with console_sessions_lock:
        expired = [
            key
            for key, session in console_sessions.items()
            if now - float(session.get("created_at") or 0) > CONSOLE_SESSION_TTL
        ]
        for key in expired:
            console_sessions.pop(key, None)
        overflow = len(console_sessions) - CONSOLE_SESSION_MAX_ENTRIES + 1
        if overflow > 0:
            oldest = sorted(
                console_sessions.items(),
                key=lambda item: float(item[1].get("last_seen_at") or item[1].get("created_at") or 0),
            )
            for key, _ in oldest[:overflow]:
                console_sessions.pop(key, None)
        console_sessions[token] = {"username": username, "created_at": now, "last_seen_at": now}
    return token


@dataclass
class ConsoleAuth:
    services: ControllerServices

    async def console_auth_middleware(self, request: Request, call_next: Callable[[Request], Any]) -> Response:
        path = request.url.path
        if getattr(request.app.state, "upgrade_review", None) is not None:
            read = request.method in {"GET", "HEAD"} and (
                path in {"/", "/dashboard", "/login", "/upgrade", "/health", "/api/auth/me"}
                or path.startswith(("/assets/", "/static/icons/"))
            )
            if not read and not (request.method == "POST" and path in {"/api/auth/login", "/api/auth/logout"}):
                return JSONResponse({"detail": "升级安全模式，业务操作和外部连接已暂停"}, status_code=423)
        if path.startswith("/api/worker/") and not compute_node_only():
            return Response(status_code=404)
        request.state.console_authenticated = bool(self.current_console_user(request))
        if console_auth_required_path(path) and not request.state.console_authenticated:
            return Response('{"detail":"请先登录"}', status_code=401, media_type="application/json")
        return await call_next(request)

    def current_console_user(self, request: Request) -> str:
        token = str(request.cookies.get(CONSOLE_SESSION_COOKIE) or "")
        if not token:
            return ""
        now = time.time()
        with console_sessions_lock:
            session = console_sessions.get(token)
            if not session:
                return ""
            if now - float(session.get("created_at") or 0) > CONSOLE_SESSION_TTL:
                console_sessions.pop(token, None)
                return ""
            session["last_seen_at"] = now
            return str(session.get("username") or "")

    def api_auth_me(self, request: Request) -> dict[str, object]:
        username = self.current_console_user(request)
        auth = self.services.system_settings().auth()
        review = getattr(request.app.state, "upgrade_review", None)
        return {
            "authenticated": bool(username),
            "username": username or auth["username"],
            **({"upgrade_review": review} if username and review is not None else {}),
        }

    async def api_auth_login(self, request: Request, response: Response) -> dict[str, object]:
        payload = await request.json()
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        auth = self.services.system_settings().auth()
        if username != auth["username"] or not secrets.compare_digest(console_password_hash(password), auth["password_hash"]):
            raise HTTPException(status_code=401, detail="用户名或密码不正确")
        token = create_console_session(username)
        response.set_cookie(
            CONSOLE_SESSION_COOKIE,
            token,
            max_age=CONSOLE_SESSION_TTL,
            httponly=True,
            samesite="lax",
        )
        return {"status": "ok", "authenticated": True, "username": username}

    def api_auth_logout(self, request: Request, response: Response) -> dict[str, object]:
        token = str(request.cookies.get(CONSOLE_SESSION_COOKIE) or "")
        if token:
            with console_sessions_lock:
                console_sessions.pop(token, None)
        response.delete_cookie(CONSOLE_SESSION_COOKIE)
        return {"status": "ok"}

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/auth/me", self.api_auth_me, methods=["GET"])
        app.add_api_route("/api/auth/login", self.api_auth_login, methods=["POST"])
        app.add_api_route("/api/auth/logout", self.api_auth_logout, methods=["POST"])
