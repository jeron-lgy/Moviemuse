"""Console dashboard, scan pages and local covers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response

from ..shared.log_service import AppLogService
from ..shared.runtime import is_relative_to, settings
from .dashboard import build_dashboard_payload
from .dependencies import ControllerServices
from .ui import frontend_app_response


@dataclass
class ConsolePages:
    services: ControllerServices
    logs: Callable[[], AppLogService]

    def dashboard_payload(self) -> dict[str, Any]:
        return build_dashboard_payload(
            self.services.subscriptions(), self.services.system_settings(), self.services.postprocess(), self.logs()
        )

    def api_dashboard(self) -> dict[str, Any]:
        return {"dashboard": self.dashboard_payload()}

    def cover(self, path: str) -> FileResponse:
        media_dirs, _, _ = settings()
        image_path = Path(path).resolve()
        allowed = any(
            media_dir.exists() and is_relative_to(image_path, media_dir.resolve())
            for media_dir in media_dirs
        )
        if not allowed or not image_path.exists() or not image_path.is_file():
            raise HTTPException(status_code=404)
        if image_path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise HTTPException(status_code=404)
        return FileResponse(image_path)

    def duplicates_page(self, legacy: int = 0) -> Response:
        return frontend_app_response()

    def scan_api_page(self) -> Response:
        return frontend_app_response()

    def register_dashboard(self, app: FastAPI) -> None:
        app.add_api_route("/api/dashboard", self.api_dashboard, methods=["GET"])

    def register_media_routes(self, app: FastAPI) -> None:
        app.add_api_route("/cover", self.cover, methods=["GET"])
        app.add_api_route("/library", self.duplicates_page, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route("/duplicates", self.duplicates_page, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route("/scan-api", self.scan_api_page, methods=["GET"], response_class=HTMLResponse)
