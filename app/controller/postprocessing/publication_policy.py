"""Retire reminders only with an explicit, linked history of custody."""
from __future__ import annotations

from ..path_mapping import rewrite_backend_path_to_console


def _complete_upgrade(previous, editions, tasks):
    """Every hop must be a committed standard upgrade. Superseded alone is not enough."""
    seen = set()
    while previous["status"] == "superseded":
        if previous["id"] in seen or not previous["metadata"].get("retained_subtitle"):
            return False
        seen.add(previous["id"])
        next_id = previous["metadata"].get("successor")
        new = next((v for v in editions if v["id"] == next_id), None)
        if not new or new["generated_by"] != "moviemuse":
            return False
        meta = new["metadata"]
        task = tasks.get(meta.get("task_id"))
        if (meta.get("previous_id") != previous["id"] or meta.get("activated_by") != "standard_upgrade"
                or not task or task["av_id"] != previous["av_id"] or task["task_type"] != "standard_upgrade"
                or task["status"] not in ("completed", "archived") or task.get("error_code")
                or task.get("source_version_id") != previous["id"]
                or task["data"].get("version_id") != next_id
                or (task["data"].get("activation") or {}).get("active_version_id") != next_id):
            return False
        previous = new
    return previous["status"] == "active" and sum(v["status"] == "active" for v in editions) == 1


def retirement_reason(row, device, task, versions, editions, tasks):
    if (row["result"] != "missing" or row.get("restored") or row.get("work_copy")
            or not row.get("archivable") or row["link"] != "linked" or task.get("error_code")):
        return None
    old, = versions
    meta = old["metadata"]
    data = task["data"]
    done = data.get("worker_done") or {}
    path = rewrite_backend_path_to_console(row["output_path"])
    if (task.get("output_path") != path or old["generated_by"] != "moviemuse" or old["file_size"] != row["size"]
            or data.get("version_id") != old["id"] or meta.get("task_id") != row["task_id"]
            or meta.get("output_sha256") != row["output_sha256"] or done.get("output_sha256") != row["output_sha256"]
            or (data.get("worker_id") or done.get("worker_id")) != device
            or (data.get("worker_job_id") or done.get("job_id")) != row["job_id"]
            or any(v["status"] == "active" and v["path"] == path for v in editions)):
        return None
    moved = meta.get("trash_result") or {}
    if (old["status"] == "trashed" and old["trashed_at"] > 0 and old["path"] == path
            and moved.get("status") == "moved" and moved.get("source") == path
            and moved.get("target") and moved["target"] != path and moved["target"] == meta.get("trashed_path")):
        return "trashed"
    if old["status"] == "superseded" and _complete_upgrade(old, editions, tasks):
        return "superseded"
    return None
