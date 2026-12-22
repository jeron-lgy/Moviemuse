"""MovieMuse console entry points and client-side navigation."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from ..shared.runtime import BASE_DIR, compute_node_only


FRONTEND_DIST = BASE_DIR.parent / "frontend" / "dist"


def frontend_index_response() -> FileResponse | None:
    frontend_index = FRONTEND_DIST / "index.html"
    if frontend_index.exists():
        return FileResponse(
            frontend_index,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return None


def frontend_app_response() -> FileResponse:
    frontend_index = frontend_index_response()
    if frontend_index:
        return frontend_index
    raise HTTPException(status_code=404, detail="MovieMuse frontend is not built. Run the frontend build first.")


def register_dashboard_pages(app: FastAPI) -> None:
    @app.get("/upgrade", response_class=HTMLResponse)
    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return RedirectResponse("/worker", status_code=307)
        return frontend_app_response()

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to manage settings.", media_type="text/plain")
        return frontend_app_response()


def register_home_pages(app: FastAPI) -> None:
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, view: str = "duplicates", legacy: int = 0) -> Response:
        if compute_node_only():
            return RedirectResponse("/worker", status_code=307)
        return frontend_app_response()


def register_subscription_pages(app: FastAPI) -> None:
    @app.get("/subscriptions", response_class=HTMLResponse)
    def subscriptions_page(request: Request, legacy: int = 0) -> Response:
        """订阅管理页面"""
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/subscription-search", response_class=HTMLResponse)
    def subscription_search_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/settings", response_class=HTMLResponse)
    def legacy_settings_page() -> RedirectResponse:
        return RedirectResponse("/subscription-settings", status_code=307)

    @app.get("/subscription-settings", response_class=HTMLResponse)
    def settings_page(request: Request, legacy: int = 0) -> Response:
        """订阅设置页面"""
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/subscription-wash", response_class=HTMLResponse)
    def subscription_wash_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/system", response_class=HTMLResponse)
    def system_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/makers", response_class=HTMLResponse)
    def makers_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/rankings", response_class=HTMLResponse)
    def rankings_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/subscription-tasks", response_class=HTMLResponse)
    def subscription_tasks_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()


def register_task_pages(app: FastAPI) -> None:
    @app.get("/transcode", response_class=HTMLResponse)
    def transcode_page(request: Request) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to manage transcode jobs.", media_type="text/plain")
        return RedirectResponse("/subtitles", status_code=303)

    @app.get("/transcode-settings", response_class=HTMLResponse)
    def transcode_settings_page(request: Request) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to manage transcode settings.", media_type="text/plain")
        return RedirectResponse("/transcode", status_code=303)

    @app.get("/automation", response_class=HTMLResponse)
    def automation_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running. Use the Unraid console to manage automation settings.", media_type="text/plain")
        return frontend_app_response()


def register_log_pages(app: FastAPI) -> None:
    @app.get("/logs", response_class=HTMLResponse)
    def logs_page(request: Request, legacy: int = 0) -> Response:
        """日志系统页面"""
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()

    @app.get("/ui-preview", response_class=HTMLResponse)
    def ui_preview_page() -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        frontend_index = frontend_index_response()
        if frontend_index:
            return frontend_index
        return Response("UI preview frontend is not built.", status_code=404, media_type="text/plain")


def register_notification_pages(app: FastAPI) -> None:
    @app.get("/notifications", response_class=HTMLResponse)
    def notifications_page(request: Request, legacy: int = 0) -> Response:
        if compute_node_only():
            return Response("MovieMuse compute node is running.", media_type="text/plain")
        return frontend_app_response()
