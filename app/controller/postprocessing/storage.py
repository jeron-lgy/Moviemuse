"""Review controller-side uncertain products separately from Worker-owned staging files."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ...shared.runtime import settings
from ...shared.transcode import manage_transcode_artifact, transcode_storage_report
from ...shared.transcode_storage import check_recorded_output, inspect_file
from ..dependencies import ComputeGateway
from ..postprocess_service import PostprocessService
from ..worker_results import transcode_attempt


_REVIEW_CODES = {"worker_output_unconfirmed", "worker_done_output_missing", "transcode_validation_failed"}


def _roots(post: PostprocessService) -> list[Path]:
    roots = list(settings()[0])
    output = post.get_settings().get("output_dir")
    if output:
        roots.append(Path(output))
    return roots


def _product(task: dict[str, Any], roots: list[Path]) -> dict[str, Any] | None:
    if task.get("status") != "failed" or task.get("error_code") not in _REVIEW_CODES or not task.get("output_path"):
        return None
    output = Path(task["output_path"])
    if output == Path(task.get("input_path") or ""):
        return None
    info = inspect_file(output, roots)
    attempt = transcode_attempt(task)
    previous = task["data"].get("output_review") or {}
    if previous.get("job_id") == attempt and previous.get("stamp") and previous["stamp"] == info.get("stamp"):
        return None
    return {"task_id": task["id"], "id": attempt, "av_id": task.get("av_id"), "output": info,
            "output_path": str(output), "error_code": task["error_code"], "finished_at": task.get("finished_at")}


def storage_report(post: PostprocessService, compute: ComputeGateway) -> dict[str, Any]:
    roots = _roots(post)
    products = [_product(task, roots) for task in post.list_tasks(statuses=["failed"], limit=None)]
    remote = bool(compute.backend_url())
    try:
        report = compute.get("/api/transcode/storage") if remote else transcode_storage_report()
    except HTTPException as exc:
        # Local product review remains available during an outage or rolling upgrade.
        report = {"database": {"status": "unavailable"}, "artifacts": [], "volumes": [],
                  "warning": "接收端不支持文件管理，请升级接收端" if exc.status_code == 404 else str(exc.detail)}
    return {**report, "remote": remote, "products": [item for item in products if item]}


def storage_action(post: PostprocessService, compute: ComputeGateway, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("scope") == "worker":
        remote = bool(compute.backend_url())
        if payload.get("remote") is not remote:
            raise HTTPException(status_code=409, detail="算力端模式已变更，请刷新")
        if remote:
            return compute.post("/api/transcode/storage", payload, timeout=75)
        return manage_transcode_artifact(payload)
    if payload.get("scope") != "controller" or payload.get("action") not in ("verify", "keep"):
        raise HTTPException(status_code=400, detail="仅可校验或保留成品")
    task = post.get_task(str(payload.get("task_id") or ""))
    roots = _roots(post)
    product = _product(task, roots) if task else None
    if (not product or product["id"] != payload.get("job_id") or not product["output"].get("stamp")
            or product["output"]["stamp"] != payload.get("stamp")):
        raise HTTPException(status_code=409, detail="任务或文件已经变化，请重新核对")
    if payload["action"] == "verify":
        return check_recorded_output({**task, "output_stamp": payload["stamp"]}, roots)
    if payload.get("confirmed") is not True:
        raise HTTPException(status_code=400, detail="请确认保留文件")
    review = {"job_id": product["id"], "stamp": payload["stamp"], "path": product["output_path"], "time": time.time()}
    if not post.update_task(task["id"], expected_status="failed", expected_updated_at=task["updated_at"],
                            data={"output_review": review}):
        raise HTTPException(status_code=409, detail="任务已变化，请刷新后核对")
    post.add_event(task["id"], "info", "output_kept", "已核对并保留成品，未执行入库或清理", review)
    return {"status": "kept"}
