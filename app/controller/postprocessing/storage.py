"""Review controller-side uncertain products separately from Worker-owned staging files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ...shared.runtime import settings, worker_id
from ...shared.compute_protocol import negotiate, require_version
from ...shared.transcode import manage_transcode_artifact, transcode_storage_report
from ...shared.transcode_storage import check_recorded_output, inspect_file
from ..dependencies import ComputeGateway
from ..database_backups import backup_status
from ..postprocess_service import PostprocessService
from ..subscriptions import resident


def _roots(post: PostprocessService) -> list[Path]:
    roots = list(settings()[0])
    output = post.get_settings().get("output_dir")
    if output:
        roots.append(Path(output))
    return roots


def _product(record: dict[str, Any], roots: list[Path]) -> dict[str, Any] | None:
    info = inspect_file(Path(record["output_path"]), roots)
    if record["kept_stamp"] and record["kept_stamp"] == info.get("stamp"):
        return None
    fields = ("task_id", "artifact_id", "worker_id", "av_id", "output_path", "error_code", "finished_at")
    return {**{key: record[key] for key in fields}, "id": record["job_id"], "output": info,
            "has_digest": bool(record["output_sha256"]), "changed": bool(record["kept_stamp"])}


def storage_report(post: PostprocessService, compute: ComputeGateway) -> dict[str, Any]:
    roots = _roots(post)
    products = [_product(record, roots) for record in post.review_products()]
    remote = bool(compute.backend_url())
    try:
        if remote:
            node = compute.status()
            protocol = negotiate(node, "storage_review")
            report = compute.get("/api/transcode/storage")
            require_version(report)
            if protocol and (report.get("worker_id") != node.get("worker_id") or not report.get("protocol_version")):
                raise HTTPException(status_code=409, detail="接收端或协议已切换，请刷新后核对")
            report["history_review"] = "history_review" in node.get("capabilities", [])
            report["history_review_v2"] = "history_review_v2" in node.get("capabilities", [])
            report["automatic_history_review"] = report["history_review_v2"] and resident.automatic_history_review()
        else:
            report = {**transcode_storage_report(), "worker_id": worker_id()}
    except HTTPException as exc:
        # Local product review remains available during an outage or rolling upgrade.
        report = {"database": {"status": "unavailable"}, "artifacts": [], "volumes": [],
                  "warning": "接收端不支持文件管理，请升级接收端" if exc.status_code == 404 else str(exc.detail)}
    return {**report, "remote": remote, "controller_database": backup_status(post.db_file),
            "products": [item for item in products if item]}


def storage_action(post: PostprocessService, compute: ComputeGateway, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("scope") == "worker":
        remote = bool(compute.backend_url())
        if payload.get("remote") is not remote:
            raise HTTPException(status_code=409, detail="算力端模式已变更，请刷新")
        node = compute.status() if remote else {}
        protocol = negotiate(node, "storage_review")
        current = node.get("worker_id") if remote else worker_id()
        if (current or "") != (payload.get("worker_id") or ""):
            raise HTTPException(status_code=409, detail="接收端已切换，请刷新后重新核对")
        if remote:
            return compute.post("/api/transcode/storage", {**payload, **protocol}, timeout=75)
        return manage_transcode_artifact(payload)
    if payload.get("scope") != "controller" or payload.get("action") not in ("verify", "keep"):
        raise HTTPException(status_code=400, detail="仅可校验或保留成品")
    records = [row for row in post.review_products(str(payload.get("task_id") or ""))
               if row["job_id"] == payload.get("job_id")
               and (not payload.get("artifact_id") or row["artifact_id"] == payload["artifact_id"])]
    roots = _roots(post)
    product = _product(records[0], roots) if len(records) == 1 else None
    if not product or not product["output"].get("stamp") or product["output"]["stamp"] != payload.get("stamp"):
        raise HTTPException(status_code=409, detail="记录或文件已经变化，请重新核对")
    record = records[0]
    if payload["action"] == "verify":
        return check_recorded_output({**record, "output_stamp": payload["stamp"]}, roots)
    if payload.get("confirmed") is not True:
        raise HTTPException(status_code=400, detail="请确认保留文件")
    if not post.keep_product(record, payload["stamp"]):
        raise HTTPException(status_code=409, detail="该记录已处理，请刷新后核对")
    if post.get_task(record["task_id"]):
        post.add_event(record["task_id"], "info", "output_kept", "已核对并保留成品，未执行入库或清理",
                       {"job_id": record["job_id"], "artifact_id": record["artifact_id"], "path": record["output_path"]})
    return {"status": "kept"}
