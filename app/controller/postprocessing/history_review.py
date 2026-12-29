"""Enrich the Worker's historical receipt review without changing tasks, paths or active versions."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path, PureWindowsPath

from fastapi import HTTPException

from ...shared.compute_protocol import VERSION, negotiate
from ...shared.sqlite_snapshots import generations
from ..path_mapping import rewrite_backend_path_to_console
from ..subscriptions.subscription_review import fingerprint
from .publication_policy import retirement_reason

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
        label = {"active": "仍登记为有效版本", "superseded": "已有历史版本", "trashed": "原版本已回收"}.get(version["status"], "版本记录")
        hints.append(f"{label} · {version['path']}")
    if row.get("source_result", row["result"]) in {"missing", "offline", "mapping", "changed"}:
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


def describe(post, plan, *, hints=True):
    rows, device = plan["rows"], plan["worker_id"]
    editions, _ = post.library_lineage([r["av_id"] for r in rows if r["av_id"]], include_trashed=True)
    task_ids = {r["task_id"] for r in rows}
    task_ids.update(v["metadata"]["task_id"] for v in editions
                    if v["metadata"].get("activated_by") == "standard_upgrade" and v["metadata"].get("task_id"))
    tasks = post.tasks_by_id(list(task_ids))
    evidence = []
    for row in rows:
        task = tasks.get(row["task_id"])
        version_id = ((task or {}).get("data") or {}).get("version_id")
        related = [v for v in editions if row["av_id"] == v["av_id"]]
        versions = [v for v in related if v["metadata"].get("task_id") == row["task_id"] or v["id"] == version_id]
        link = _binding(row, device, task, versions)
        safe = link not in ("conflict", "active_task")
        missing = row.get("source_result", row["result"]) == "missing"
        path = rewrite_backend_path_to_console(row["output_path"]) if missing else None
        active_missing = missing and any(v["status"] == "active" and v["path"] == path for v in related)
        row.update(link=link, active_missing=active_missing,
                   hints=_clues(post.db_file, row, versions, device, task) if hints else [],
                   eligible=(row["result"] == "ready" and safe and not row.get("archived")
                             and not (row.get("work_copy") and (plan["paused"] or plan.get("automatic")))),
                   archivable=bool(row.get("archivable") and safe and not row.get("archived")))
        if row.get("previous_mismatch"):
            row["hints"].append("上次内容与原回执不符，请人工核对。后台不会重复读取同一文件。")
        if row.get("deferred"):
            row["hints"].append("上次核对未完成，后台暂缓重试。仍可手动核对。")
        if row.get("work_copy"):
            row["hints"].append("工作副本需沿用独立交接流程，不能忽略提醒。")
        row["retirement"] = retirement_reason(row, device, task, versions, related, tasks)
        evidence.append((row["job_id"], row["result"], link, row["eligible"], row["archivable"],
                         row["active_missing"], row["retirement"], (task or {}).get("updated_at"),
                         [(v["id"], v["path"], v["status"]) for v in sorted(related, key=lambda v: v["id"])]))
    plan["approval"] = fingerprint([device, plan["token"], evidence])
    return plan


def _call(compute, device, operation, token=None, **values):
    result = compute.post(ENDPOINT, dict(protocol_version=VERSION, worker_id=device, action=operation,
                                       token=token, **values), timeout=75)
    if (result.get("protocol_version") != VERSION or result.get("worker_id") != device
            or not result.get("token") or operation != "preview" and result["token"] != token):
        raise HTTPException(409, "算力端或核对范围已变化")
    return result


def request(post, compute, payload):
    action = payload.get("action")
    device = payload.get("worker_id")
    token = payload.get("token")
    if (action not in ("preview", "status", "start", "cancel", "archive", "restore") or not compute.backend_url()
            or not isinstance(device, str) or not device):
        raise HTTPException(400, "请在原 Windows 算力端在线时核对")
    if action in ("status", "cancel"):
        return _call(compute, device, action, token)
    node = compute.status()
    negotiate(node, "history_review")
    if not node.get("online") or node.get("worker_id") != device or "history_review" not in node.get("capabilities", []):
        raise HTTPException(409, "算力端离线、设备已变化或版本不支持")
    extended = "history_review_v2" in node["capabilities"]
    if action == "preview":
        return describe(post, _call(compute, device, "preview", extended=extended))
    if payload.get("confirmed") is not True or not token:
        raise HTTPException(409, "请明确确认核对范围")
    paused = node.get("compute_enabled") is False
    if action == "start" and node.get("compute_enabled") is not True:
        if not (extended and paused and payload.get("allow_paused") is True):
            raise HTTPException(409, "暂停期间请单独确认本次核对，旧版算力端需升级")
    if action != "start" and not extended:
        raise HTTPException(409, "归档需要两端均升级至 v3.2.11")
    plan = describe(post, _call(compute, device, "status", token), hints=False)
    if (plan["state"] != "preview" or plan.get("automatic") or paused != plan["paused"]
            or bool(plan.get("extended")) != extended or payload.get("approval") != plan["approval"]):
        raise HTTPException(409, "任务、版本或核对范围已变化，请重新预览")
    flag = {"start":"eligible", "archive":"archivable", "restore":"archived"}[action]
    allowed = [row["job_id"] for row in plan["rows"] if row.get(flag)]
    ids = payload.get("ids", allowed if action == "start" else None)
    if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids)
            or len(ids) != len(set(ids)) or not set(ids) <= set(allowed)):
        raise HTTPException(409, "请选择当前可操作的记录")
    if action == "start":
        return _call(compute, device, "start", token, ids=ids, confirmed=True, allow_paused=paused)
    _call(compute, device, action, token, ids=ids, confirmed=True)
    return describe(post, _call(compute, device, "preview", extended=True))


def idle_review(post, compute, pinned_device=""):
    """Private scheduler entry point, never selected by an incoming browser payload."""
    if not compute.backend_url() or post.active_worker_count():
        return
    try:
        node = compute.status()
        device = node.get("worker_id")
        if (not device or (pinned_device and device != pinned_device) or not node.get("online")
                or node.get("compute_enabled") is not True or node.get("history_review")
                or "history_review_v2" not in (node.get("capabilities") or [])
                or any((node.get(k) or {}).get("active") != 0 for k in ("transcode_jobs", "jobs"))
                or not node.get("publication_pending")):
            return
        negotiate(node, "history_review_v2")
        # Each decision consumes its preview. The Worker refuses to replace a live manual one.
        plan = None
        for reason in ("trashed", "superseded", None):
            if plan is None:
                plan = describe(post, _call(compute, device, "preview", extended=True, automatic=True), hints=False)
                if not plan.get("automatic") or plan["state"] != "preview" or plan["paused"]:
                    return
            if reason:
                ids = [r["job_id"] for r in plan["rows"] if r["retirement"] == reason]
            else:
                ids = [r["job_id"] for r in plan["rows"] if r["eligible"]
                       and not r.get("previous_mismatch") and not r.get("work_copy") and not r.get("deferred")]
            if not ids:
                continue
            if post.active_worker_count():
                return
            fresh = describe(post, _call(compute, device, "status", plan["token"]), hints=False)
            if fresh["approval"] != plan["approval"] or fresh["state"] != "preview" or fresh["paused"]:
                return
            result = _call(compute, device, "archive" if reason else "start", plan["token"],
                           confirmed=True, automatic=True, reason=reason, ids=ids)
            plan = None
            if not reason:
                return result
    except HTTPException as exc:
        # Pairing changes, pauses, user decisions and offline nodes defer to a later idle pass.
        logging.getLogger(__name__).debug("历史成品自动核对暂缓，状态码 %s", exc.status_code)
