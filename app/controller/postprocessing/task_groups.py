"""One primary group per displayed task and reversible local queue decisions."""
import json
import time

from fastapi import HTTPException

from ..postprocess_service import (TERMINAL_TASK_STATUSES, _dispatch_conflicts, row_to_task,
                                   task_in_automation_window)
from ..subscriptions import resident
from .queue import RUNNABLE_POSTPROCESS_STATUSES

GROUPS = ("current", "review", "paused", "history")
CATEGORIES = {
    "current": {"running", "waiting"},
    "review": {"failed", "blocked"},
    "paused": {"paused"},
    "history": {"completed", "skipped", "archived", "cancelled", "detached"},
}


def category(item):
    raw = item["raw"]
    key = item["status_key"]
    if key == "paused":
        return key
    if raw.get("dispatch_blocked") or raw.get("error_code") == "worker_cancel_review":
        return "blocked"
    if key in {"running", "translating"}:
        return "running"
    if key in {"queued", "translation_queued"}:
        return "waiting"
    if key == "completed" and (raw.get("partial_success") or item.get("can_retry") and item["source_type"] == "postprocess"):
        return "failed"
    return key


def source(item):
    if item["source_type"] == "subtitle":
        return "subtitle"
    task = item["raw"]
    return "standard" if task.get("standard_progress") else task.get("task_type") or "other"


def allowed(task, action):
    status = task["status"]
    if task.get("standard_progress") or task.get("error_code") == "worker_cancel_review":
        return False
    if action == "run":
        return (resident.production() and status in RUNNABLE_POSTPROCESS_STATUSES and not task.get("automation_held")
                and not task.get("dispatch_blocked") and not task.get("batch_pending"))
    if action == "pause":
        return status in RUNNABLE_POSTPROCESS_STATUSES and not task.get("automation_held")
    if action == "archive":
        return status in {"completed", "ignored", "failed", "expired", "paused"} or (
            task.get("automation_held") and status in {"waiting_input", "mteam_searching", "mteam_not_found"})
    return (action == "restore" and status in {"paused", "archived"}
            and bool((task.get("data") or {}).get("queue_decisions")))


def selection_item(item):
    """Small snapshots only. Never send every task's payload for a cross-page selection."""
    raw = item["raw"]
    post = item["source_type"] == "postprocess"
    key = raw["id"]
    return dict(id=("postprocess:" if post else "subtitle:") + key, rawId=key if post else "",
                fileId="" if post else key, sourceType=item["source_type"],
                title=raw.get("av_id") or str(raw.get("video_path") or key).replace(chr(92), "/").split("/")[-1],
                statusKey=item["status_key"], version=raw.get("updated_at") or raw.get("created_at") or 0,
                status=raw.get("status"), scheduled=resident.production(), canRun=item["can_run"], canRetry=item["can_retry"],
                retryRecognition=item["retry_recognition"], partial=bool(raw.get("partial_success")),
                actions=[a for a in ("pause", "archive", "restore") if post and allowed(raw, a)])


def focused(items, focus):
    """Read-only drill-down across groups. Never expand a stale ID to a whole number."""
    kind, _, target = focus.partition(":")
    if not target or len(target) > 4096:
        raise HTTPException(400, "无效的任务定位条件")
    if kind == "postprocess":
        return [i for i in items if i["source_type"] == kind and i["raw"]["id"] == target]
    if kind == "av":
        return [i for i in items if i["source_type"] == "postprocess" and i["raw"].get("av_id") == target]
    keys = set(target.split(","))
    if kind == "subtitle":
        return [i for i in items if i["source_type"] == kind and i["raw"]["id"] in keys]
    if kind == "files":
        from ..media_links import key_for
        from ..path_mapping import rewrite_backend_path_to_console
        return [i for i in items if i["source_type"] == "subtitle" and i["raw"].get("video_path")
                and key_for(rewrite_backend_path_to_console(i["raw"]["video_path"])) in keys]
    raise HTTPException(400, "无效的任务定位条件")


def group_items(items, scope, category_filter, origin, *, across=False):
    if scope not in GROUPS or category_filter not in {"all", *CATEGORIES[scope]}:
        raise HTTPException(400, "无效的任务分组或状态")
    categories = {k: 0 for keys in CATEGORIES.values() for k in keys}
    groups = dict.fromkeys(GROUPS, 0)
    visible = []
    origins = set()
    for item in items:
        kind = source(item)
        origins.add(kind)
        if origin != "all" and kind != origin:
            continue
        key = category(item)
        group = next(g for g, keys in CATEGORIES.items() if key in keys)
        categories[key] += 1
        groups[group] += 1
        if (across or group == scope) and category_filter in ("all", key):
            visible.append(item)
    return visible, {**categories, **groups, "total": sum(groups.values())}, sorted(origins)


def batch_decision(center, payload):
    action, refs = payload.get("action"), payload.get("items")
    if (action not in ("pause", "archive", "restore", "run") or payload.get("confirmed") is not True
            or not isinstance(refs, list) or not refs or len(refs) > 1000
            or any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"]
                   or type(r.get("version")) not in (float, int) for r in refs)
            or len({r["id"] for r in refs}) != len(refs)):
        raise HTTPException(400, "需要确认唯一任务和版本")
    post = center.services.postprocess()
    managed = {j.get("task") for j in resident.jobs()}
    results = []
    with post._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        since = post._automation_since(conn)
        blocked = _dispatch_conflicts(conn) if action == "run" else set()
        for ref in refs:
            key = ref["id"]
            row = conn.execute("SELECT * FROM postprocess_tasks WHERE id=?", (key,)).fetchone()
            task = row_to_task(row) if row else None
            if task:
                task["dispatch_blocked"] = key in blocked
                task["batch_pending"] = task["data"].get("batch_run_at") == task["updated_at"]
                task["automation_held"] = (task["status"] not in TERMINAL_TASK_STATUSES
                                           and not task_in_automation_window(task, since))
            if (not task or key in managed or task["updated_at"] != ref["version"]
                    or task["status"] != ref.get("status") or not allowed(task, action)):
                results.append(dict(task_id=key, outcome="skipped", message="任务已变化或受保护"))
                continue
            data = task["data"]
            now = time.time()
            data.pop("batch_run_at", None)
            if action == "run":
                data["batch_run_at"] = now
                status = task["status"]
            else:
                stack = data.setdefault("queue_decisions", [])
                if action == "restore":
                    status = stack.pop()["status"]
                    if not stack:
                        del data["queue_decisions"]
                else:
                    stack.append(dict(status=task["status"], at=now))
                    status = "paused" if action == "pause" else "archived"
            conn.execute("UPDATE postprocess_tasks SET status=?, updated_at=?, data_json=? WHERE id=?",
                         (status, now, json.dumps(data, ensure_ascii=False), key))
            results.append(dict(task_id=key, outcome="accepted", message="已加入手动队列" if action == "run" else "已更新任务分组"))
    return {"results": results}
