"""Enrich the Worker's historical receipt review without changing tasks, paths or active versions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path, PureWindowsPath

from fastapi import HTTPException

from ...shared.compute_protocol import VERSION, negotiate
from ...shared.sqlite_snapshots import generations
from ..path_mapping import rewrite_backend_path_to_console
from ..subscriptions.subscription_review import fingerprint

ENDPOINT = "/api/transcode/history-review"


def _read(path, query, params):
    """Optional clues from existing databases. No directory scan or creation of a new database."""
    try:
        if path.is_file() and not path.is_symlink():
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
                return db.execute(query, params).fetchall()
    except (OSError, sqlite3.Error, OverflowError):
        pass
    return []


def _backup_match(path, row, device):
    for snapshot in generations(path):
        for av, raw in _read(snapshot, "SELECT av_id,data_json FROM postprocess_tasks WHERE id=?", (row["task_id"],)):
            try:
                data = json.loads(raw)
                done = data.get("worker_done") or {}
                if (av == row["av_id"] and (data.get("worker_job_id") or done.get("job_id")) == row["job_id"]
                        and (data.get("worker_id") or done.get("worker_id")) == device
                        and done.get("output_sha256") == row["output_sha256"]):
                    return True
            except (AttributeError, ValueError, TypeError):
                continue
    return False


def _clues(path, row, versions, device, task):
    folder = path.parent
    hints = []
    if not task and _backup_match(path, row, device):
        hints.append("控制端快照有同一转码回执，未重建任务")
    for version in versions:
        label = {"active": "仍登记为有效版本", "superseded": "已有历史版本"}.get(version["status"], "版本记录")
        hints.append(f"{label} · {version['path']}")
    if row["result"] in {"missing", "offline", "mapping", "changed"}:
        mapped = rewrite_backend_path_to_console(row["output_path"])
        for source in {mapped, *(v["path"] for v in versions)}:
            targets = _read(folder / "movie_dedupe.sqlite3",
                            "SELECT target FROM moves WHERE source=? ORDER BY id DESC LIMIT 2", (source,))
            hints.extend(f"移动记录 · {target}" for target, in targets)
    if row["size"] and row["mtime_ns"]:
        matches = _read(folder / "scan_cache.sqlite3",
                        "SELECT path FROM duplicate_scan_files WHERE missing=0 AND name=? AND size_bytes=? "
                        "AND abs(mtime_ns-?) < 1000 LIMIT 2",
                        (PureWindowsPath(row["output_path"]).name, row["size"], row["mtime_ns"]))
        if len(matches) == 1:
            hints.append(f"扫描索引有同名、同大小、同修改时间记录 · {matches[0][0]}")
        elif matches:
            hints.append("扫描索引有多个候选，需人工核对")
    return hints


def _binding(row, device, task, versions):
    data = (task or {}).get("data") or {}
    done = data.get("worker_done") or {}
    if task and task["status"] not in ("completed", "archived"):
        return "active_task"
    if task and (task["av_id"] != row["av_id"]
                 or any(value and value != row["job_id"] for value in (data.get("worker_job_id"), done.get("job_id")))
                 or any(value and value != device for value in (data.get("worker_id"), done.get("worker_id")))
                 or done.get("output_sha256") and done["output_sha256"] != row["output_sha256"]):
        return "conflict"
    if len(versions) > 1:
        return "conflict"
    if versions:
        version = versions[0]
        meta = version["metadata"]
        if ((meta.get("output_sha256") and meta["output_sha256"] != row["output_sha256"])
                or (meta.get("task_id") and meta["task_id"] != row["task_id"])
                or (data.get("version_id") and data["version_id"] != version["id"])):
            return "conflict"
    if task and versions:
        return "linked"
    return "task" if task else "version" if versions else "independent"


def describe(post, plan):
    rows, device = plan["rows"], plan["worker_id"]
    tasks = post.tasks_by_id([r["task_id"] for r in rows])
    editions, _ = post.library_lineage(r["av_id"] for r in rows if r["av_id"])
    evidence = []
    for row in rows:
        task = tasks.get(row["task_id"])
        version_id = ((task or {}).get("data") or {}).get("version_id")
        versions = [v for v in editions if row["av_id"] == v["av_id"] and
                    (v["metadata"].get("task_id") == row["task_id"] or v["id"] == version_id)]
        link = _binding(row, device, task, versions)
        row.update(link=link, hints=_clues(post.db_file, row, versions, device, task),
                   eligible=row["result"] == "ready" and link not in ("conflict", "active_task"))
        evidence.append((row["job_id"], link, row["eligible"], (task or {}).get("updated_at"),
                         [(v["id"], v["path"], v["status"]) for v in versions]))
    plan["approval"] = fingerprint([device, plan["token"], evidence])
    return plan


def request(post, compute, payload):
    action = payload.get("action")
    device = payload.get("worker_id")
    if (action not in ("preview", "status", "start", "cancel") or not compute.backend_url()
            or not isinstance(device, str) or not device):
        raise HTTPException(400, "请在原 Windows 算力端在线时核对")
    if action in ("preview", "start"):
        node = compute.status()
        negotiate(node, "history_review")
        if not node.get("online") or node.get("worker_id") != device or "history_review" not in node.get("capabilities", []):
            raise HTTPException(409, "算力端离线、设备已变化或版本不支持")
        if action == "start" and (payload.get("confirmed") is not True or node.get("compute_enabled") is not True):
            raise HTTPException(409, "请恢复算力并确认核对范围")

    def call(operation, **values):
        result = compute.post(ENDPOINT, dict(protocol_version=VERSION, worker_id=device, action=operation,
                                           token=payload.get("token"), **values), timeout=75)
        if (result.get("protocol_version") != VERSION or result.get("worker_id") != device
                or not result.get("token") or operation != "preview" and result["token"] != payload.get("token")):
            raise HTTPException(409, "算力端或核对范围已变化")
        return result

    if action == "preview":
        return describe(post, call("preview"))
    if action == "start":
        plan = describe(post, call("status"))
        ids = [row["job_id"] for row in plan["rows"] if row["eligible"]]
        if not ids or plan["state"] != "preview" or payload.get("approval") != plan["approval"]:
            raise HTTPException(409, "任务、版本或核对范围已变化，请重新预览")
        return call("start", ids=ids, confirmed=True)
    return call(action)
