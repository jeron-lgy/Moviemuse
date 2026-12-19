"""Desktop client assets and client-only browser routes."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response

from ..shared.runtime import BASE_DIR, compute_node_only


WORKER_UI_DIST = next(
    (path for path in (BASE_DIR.parent / "worker-ui", BASE_DIR.parent / "frontend" / "worker-dist") if path.exists()),
    BASE_DIR.parent / "frontend" / "worker-dist",
)


def worker_app_response() -> FileResponse:
    worker_index = WORKER_UI_DIST / "index.html"
    if worker_index.exists():
        return FileResponse(worker_index, headers={"Cache-Control": "no-store"})
    raise HTTPException(status_code=404, detail="MovieMuse Worker UI is not built. Run npm run build:worker first.")


def register_worker_ui(app: FastAPI) -> None:
    @app.get("/worker", response_class=HTMLResponse)
    @app.get("/worker/{worker_path:path}", response_class=HTMLResponse)
    def worker_console(worker_path: str = "") -> Response:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="Worker 控制台仅在 Windows 算力端启用")
        return worker_app_response()
