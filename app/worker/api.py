"""Worker HTTP endpoints. The application supplies its lazy subtitle service."""

from __future__ import annotations

import ipaddress
import os
import secrets
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request

from ..shared.access import require_subtitle_token
from ..shared.metrics import gpu_summary
from ..shared.runtime import compute_node_only, settings
from ..shared.subtitle_service import SubtitleService, load_compute_config, save_compute_config
from .history_review import history_review
from .pairing import (
    consume_worker_pairing_code,
    record_worker_pairing_failure,
    require_worker_model_access,
    worker_pairing_attempt_allowed,
    worker_pairing_payload,
)
from .runtime import (
    get_worker_gpu_runtime_service,
    get_worker_model_service,
    get_worker_software_update_service,
    worker_readiness_service,
    worker_runtime_control,
)
from .status import scan_worker_readiness, worker_console_payload, worker_discovery_payload
from .worker_service import whisper_model_recommendation


def register_worker_routes(app: FastAPI, get_subtitle_service: Callable[[], SubtitleService]) -> None:
    @app.post("/api/transcode/history-review", dependencies=[Depends(require_subtitle_token)])
    def api_history_review(payload: dict[str, Any]) -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(404, "请通过原算力端核对")
        return history_review.request(payload, get_subtitle_service=get_subtitle_service)

    @app.get("/api/worker/discovery")
    def api_worker_discovery() -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="当前实例不是 Windows 算力端")
        return worker_discovery_payload()

    @app.post("/api/worker/pair")
    async def api_worker_pair(request: Request) -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="当前实例不是 Windows 算力端")
        client_host = str(request.client.host if request.client else "")
        try:
            client_ip = ipaddress.ip_address(client_host)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="配对仅允许来自局域网") from exc
        if not (client_ip.is_private or client_ip.is_loopback):
            raise HTTPException(status_code=403, detail="配对仅允许来自局域网")
        if not worker_pairing_attempt_allowed():
            raise HTTPException(status_code=429, detail="配对尝试过于频繁，请稍后再试")
        payload = await request.json()
        if not isinstance(payload, dict) or not consume_worker_pairing_code(str(payload.get("pairing_code") or "")):
            record_worker_pairing_failure()
            raise HTTPException(status_code=401, detail="配对码不正确或已过期")
        token = secrets.token_urlsafe(32)
        _, _, data_dir = settings()
        config = load_compute_config(data_dir)
        config["subtitle_api_token"] = token
        controller_url = str(payload.get("controller_url") or "").strip().rstrip("/")
        if controller_url:
            config["paired_controller_url"] = controller_url
        save_compute_config(data_dir, config)
        return {"status": "ok", "token": token, "worker": worker_discovery_payload()}

    @app.get("/api/worker/status", dependencies=[Depends(require_worker_model_access)])
    def api_worker_status() -> dict[str, Any]:
        payload = worker_console_payload(get_subtitle_service())
        payload["pairing"] = worker_pairing_payload(include_code=True)
        return payload

    @app.get("/api/worker/readiness", dependencies=[Depends(require_worker_model_access)])
    def api_worker_readiness() -> dict[str, Any]:
        return worker_readiness_service.snapshot()

    @app.post("/api/worker/readiness/scan", dependencies=[Depends(require_worker_model_access)])
    def api_worker_readiness_scan() -> dict[str, Any]:
        if not compute_node_only():
            raise HTTPException(status_code=404, detail="自动体检仅在 Windows 算力端启用")
        return scan_worker_readiness(get_subtitle_service())

    @app.post("/api/worker/runtime/{action}", dependencies=[Depends(require_worker_model_access)])
    def api_worker_runtime_action(action: str) -> dict[str, Any]:
        if action == "start":
            runtime = worker_runtime_control.set_enabled(True)
        elif action == "stop":
            runtime = worker_runtime_control.set_enabled(False)
        else:
            raise HTTPException(status_code=404, detail="不支持的算力端操作")
        return {"status": "ok", **runtime}

    @app.get("/api/worker/models", dependencies=[Depends(require_worker_model_access)])
    def api_worker_models() -> dict[str, Any]:
        service = get_subtitle_service()
        manager = get_worker_model_service()
        gpus = gpu_summary()
        return {
            "models": manager.models(service.settings.default_model),
            "storage": manager.storage(),
            "downloads": manager.downloads(),
            "active_model": service.settings.default_model,
            "managed_by": "MovieMuse 控制端",
            "recommendation": whisper_model_recommendation(gpus),
        }

    @app.post("/api/worker/models/check-updates", dependencies=[Depends(require_worker_model_access)])
    def api_worker_check_model_updates(force: bool = False) -> dict[str, Any]:
        service = get_subtitle_service()
        manager = get_worker_model_service()
        result = manager.check_updates(force=force)
        return {"status": "ok", **result, "models": manager.models(service.settings.default_model)}

    @app.get("/api/worker/software-update", dependencies=[Depends(require_worker_model_access)])
    def api_worker_software_update() -> dict[str, Any]:
        return get_worker_software_update_service().status()

    @app.get("/api/worker/gpu-runtime", dependencies=[Depends(require_worker_model_access)])
    def api_worker_gpu_runtime() -> dict[str, Any]:
        return get_worker_gpu_runtime_service().status()

    @app.post("/api/worker/gpu-runtime/install", dependencies=[Depends(require_worker_model_access)])
    def api_worker_install_gpu_runtime() -> dict[str, Any]:
        try:
            return get_worker_gpu_runtime_service().start_install()
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/worker/software-update/check", dependencies=[Depends(require_worker_model_access)])
    def api_worker_check_software_update(force: bool = False) -> dict[str, Any]:
        return get_worker_software_update_service().check(force=force)

    @app.post("/api/worker/models/{model_id}/download", dependencies=[Depends(require_worker_model_access)])
    def api_worker_download_model(model_id: str) -> dict[str, Any]:
        try:
            service = get_subtitle_service()
            manager = get_worker_model_service()
            target = manager.model_dir / model_id
            if target.exists() and Path(str(service.settings.default_model or "")).name == model_id:
                raise PermissionError("当前生效模型由 MovieMuse 控制端管理，请先在控制端切换模型再修复")
            return {"status": "accepted", "download": manager.start_download(model_id)}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/worker/models/{model_id}/update", dependencies=[Depends(require_worker_model_access)])
    def api_worker_update_model(model_id: str) -> dict[str, Any]:
        service = get_subtitle_service()
        if Path(str(service.settings.default_model or "")).name == model_id:
            raise HTTPException(status_code=409, detail="当前生效模型由 MovieMuse 控制端管理，请先在控制端切换模型再更新")
        try:
            return {
                "status": "accepted",
                "download": get_worker_model_service().start_download(model_id, replace=True),
            }
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/worker/model-downloads/{job_id}/{action}", dependencies=[Depends(require_worker_model_access)])
    def api_worker_download_action(job_id: str, action: str) -> dict[str, Any]:
        manager = get_worker_model_service()
        try:
            if action == "pause":
                job = manager.pause(job_id)
            elif action == "resume":
                job = manager.resume(job_id)
            elif action == "cancel":
                job = manager.cancel(job_id)
            else:
                raise HTTPException(status_code=404, detail="不支持的下载操作")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="下载任务不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "ok", "download": job}

    @app.post("/api/worker/models/{model_id}/verify", dependencies=[Depends(require_worker_model_access)])
    def api_worker_verify_model(model_id: str) -> dict[str, Any]:
        try:
            return {"status": "ok", "verification": get_worker_model_service().validate(model_id)}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/worker/models/{model_id}", dependencies=[Depends(require_worker_model_access)])
    def api_worker_remove_model(model_id: str) -> dict[str, str]:
        service = get_subtitle_service()
        try:
            get_worker_model_service().remove(model_id, service.settings.default_model)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.post("/api/worker/models/{model_id}/open-folder", dependencies=[Depends(require_worker_model_access)])
    def api_worker_open_model_folder(model_id: str) -> dict[str, str]:
        manager = get_worker_model_service()
        try:
            manager.validate(model_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        path = manager.model_dir / model_id
        if not path.exists():
            path = manager.model_dir
        if os.name != "nt":
            raise HTTPException(status_code=501, detail="仅 Windows 算力端支持打开文件夹")
        os.startfile(str(path))  # type: ignore[attr-defined]
        return {"status": "ok", "path": str(path)}

    @app.get("/api/worker/diagnostics", dependencies=[Depends(require_worker_model_access)])
    def api_worker_diagnostics() -> dict[str, Any]:
        payload = worker_console_payload(get_subtitle_service())
        return {
            "hostname": payload["hostname"],
            "online": payload["online"],
            "compute_enabled": payload["compute_enabled"],
            "runtime_changed_at": payload["runtime_changed_at"],
            "build_version": payload["build_version"],
            "software_update": payload["software_update"],
            "gpu_runtime": payload["gpu_runtime"],
            "model_recommendation": payload["model_recommendation"],
            "readiness": payload["readiness"],
            "uptime_seconds": payload["uptime_seconds"],
            "hardware": payload["hardware"],
            "effective_config": payload["effective_config"],
            "counts": payload["counts"],
            "last_error": payload["last_error"],
            "generated_at": payload["updated_at"],
        }
