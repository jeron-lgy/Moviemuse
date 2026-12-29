"""Standard library's persistent, per-download journal. No global qB adoption."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from . import trial

TERMINAL = {"done", "skipped"}
RESUMABLE = {"downloading", "stage", "linking", "metadata", "processing", "publish", "commit",
             "indexing", "settling", "confirmed"}


def production():
    """The release controller owns its queue. Never promote a preview instance."""
    return (os.getenv("MOVIEMUSE_STANDARD") == "1"
            and os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") != "1"
            and os.getenv("MOVIEMUSE_INSTANCE_ID") != "unraid-dev"
            and os.getenv("COMPUTE_NODE_ONLY", "0") != "1")


def enabled():
    return production() or (os.getenv("MOVIEMUSE_STANDARD") == "1" and os.getenv("MOVIEMUSE_INSTANCE_ID") == "unraid-dev"
            and os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1")


def root():
    return trial.ROOT / "resident"


def automatic():
    return enabled() and (root() / "automatic").is_file()


def automatic_history_review():
    """Independent of download scheduling and of the work-copy retention policy."""
    return (production() and os.getenv("MOVIEMUSE_SAFE_MODE") != "1"
            and os.getenv("MOVIEMUSE_ACCEPTANCE") != "1"
            and os.getenv("MOVIEMUSE_AUTO_HISTORY_REVIEW", "1") == "1")


def write(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name("." + uuid4().hex)
    with tmp.open("x", encoding="utf-8") as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def path(run):
    if not re.fullmatch("mm(?:std|dev)-[a-f0-9]{16}", run):
        raise ValueError("任务标识不合法")
    return root() / (run + ".json")


def read(run):
    data = json.loads(path(run).read_bytes())
    if data["run"] != run or not data.get("resident"):
        raise ValueError("任务归属异常")
    return data


def jobs():
    if not enabled():
        return []
    return sorted((read(p.stem) for prefix in ("mmdev", "mmstd")
                   for p in root().glob(prefix + "-*.json")), key=lambda j: j["created"])


def active():
    return [j for j in jobs() if j["phase"] not in TERMINAL]


def save(job):
    file = path(job["run"])
    if file.exists():
        old = read(job["run"])
        if old["revision"] != job.get("revision") or old["av"] != job["av"]:
            raise RuntimeError("任务状态已更新")
    job["revision"] = job.get("revision", 0) + 1
    job["updated"] = time.time()
    # The preflight snapshot is needed only in memory before the qB POST.
    write(file, {k: v for k, v in job.items() if k not in {"excluded", "excluded_hashes"}})


def set_auto(value):
    with trial.LOCK:
        if not enabled():
            raise HTTPException(409, "未运行标准库")
        if value:
            write(root() / "automatic", True)
        else:
            (root() / "automatic").unlink(missing_ok=True)
    return {"automatic": automatic()}


def resume(services, av, task_id=""):
    """Retry the journaled check. Never add a torrent, clear receipts or reset a task."""
    with trial.LOCK:
        matches = [j for j in active() if j["av"] == av]
        if len(matches) != 1 or matches[0]["phase"] != "held" or matches[0].get("resume") not in RESUMABLE:
            raise HTTPException(409, "没有可复查的标准库任务")
        job = matches[0]
        if task_id and job.get("task") != task_id:
            raise HTTPException(409, "任务关联已变化，请刷新后核对")
        task = services.postprocess().get_task(job["task"])
        kind = "standard_upgrade" if job.get("upgrade") else "subscription"
        if (not task or task["av_id"] != av or task["task_type"] != kind
                or task["torrent_hash"] != job["hash"] or task["status"] in
                {"failed", "cancelled", "conflict", "ignored", "expired"}):
            raise HTTPException(409, "请先在任务中心核对原任务")
        trial.update(job, job["resume"], failures=0, retry_at=0, message="重新核对原任务")
        return {"status": "queued", "av_id": av}


def resume_subtitle_repair(previous, updated):
    """Follow an explicitly requested repair. Never retry or dispatch a job here."""
    if not enabled() or previous.get("task_type") != "subscription":
        return False
    old = previous.get("data") or {}
    data = updated.get("data") or {}
    rec = old.get("instant_play") or {}
    if (not rec.get("owner") or not rec.get("run") or not old.get("subtitle_failure")
            or not old.get("subtitle_job_id") or not data.get("subtitle_repair_only")
            or updated.get("status") != "subtitle_processing" or not data.get("subtitle_job_id")
            or data["subtitle_job_id"] == old["subtitle_job_id"]
            or updated.get("id") != previous.get("id") or updated.get("av_id") != previous.get("av_id")
            or updated.get("torrent_hash") != previous.get("torrent_hash")
            or data.get("instant_play") != rec or not old.get("version_id")
            or (data.get("subtitle_repair_target") or {}).get("version_id") != old["version_id"]):
        return False
    with trial.LOCK:
        job = read(rec["run"])
        if (job["phase"] != "held" or job.get("resume") != "processing" or job.get("upgrade")
                or job.get("task") != previous["id"] or job["av"] != previous["av_id"]
                or job.get("hash") != previous["torrent_hash"]
                or (job.get("record") or {}).get("owner") != rec["owner"]
                or not job.get("worker") or job["worker"] != data.get("subtitle_worker_id")
                or job["worker"] != old.get("worker_id")):
            return False
        if job.get("subtitle_hold") != old["subtitle_job_id"]:
            # The first resident version recorded this one hold without a separate field.
            if "subtitle_hold" in job or job.get("message") != "原片可播，字幕失败。请在任务中心补做字幕，完成后重新核对":
                return False
        trial.update(job, "processing", failures=0, retry_at=0, subtitle_hold=None,
                     message="原片可播，正在补做字幕")
        return True


def view(services, records, state):
    from . import stages
    from .manual_wash import watches
    from ..subscription_status import present_subscription
    from .maintenance import current_finding
    history = jobs()
    latest = {j["av"]: j for j in history if j.get("phase") == "done"}
    tracked = watches()
    candidates = {j["av"]: j for j in history if j.get("candidate_saved")}
    current = [j for j in history if j["phase"] not in TERMINAL]
    ids = [j["task"] for j in current if j.get("task") and j.get("hash")]
    tasks = services.postprocess().tasks_by_id(ids) if ids else {}
    stages.attach(tasks.values(), current)
    by_av = {j["av"]: j for j in current}
    eligible = enrolled(history)
    auto = automatic()
    pending = trial.ROOT / "migration-findings.json"
    findings = json.loads(pending.read_bytes()) if pending.is_file() else {}
    from .history_audit import presentation
    audits = services.postprocess().history_audits() if production() else {}
    for row in records:
        job = by_av.get(row["id"])
        watch = tracked.get(row["id"])
        if watch and watch.get("subscribed") == row.get("subscribed_at"):
            row["wash_watch"] = watch
        candidate = candidates.get(row["id"])
        if candidate and candidate["upgrade"]["item"] == row.get("jellyfin_item_id"):
            row["wash_candidate_task"] = candidate["task"]
        row["standard_available"] = not job and trial.existing_allowed(row, state, eligible)
        row["standard_auto"] = auto and row["standard_available"] and row["id"] in eligible
        if job:
            row.update(standard_phase=job["phase"], download_status="processing", download_message=job["message"])
            task = tasks.get(job.get("task")) or {}
            progress = task.get("standard_progress")
            if progress:
                row.update(standard_progress=progress, standard_task_id=task["id"], download_message=progress["message"])
                if progress["original"]:
                    row["standard_item_id"] = job["record"]["item"]
                if job["phase"] == "downloading":
                    row["download_status"] = "downloading"
            if job["phase"] == "held":
                row.update(download_status="error", needs_attention=True, standard_resume=job.get("resume") in RESUMABLE)
        finding = current_finding(row)
        if (not finding or finding.get("previous")) and row["id"] in audits and not row["standard_available"]:
            finding = presentation(audits[row["id"]])
        prior = findings.get(row["id"])
        if (not finding and prior and prior["item"] == row.get("jellyfin_item_id")
                and prior.get("path") == row.get("jellyfin_path")
                and prior.get("checked") == row.get("library_checked_at")):
            finding = dict(tier="E", reason=prior["reason"])
        present_subscription(row, job or latest.get(row["id"]), enrolled=row["id"] in eligible, finding=finding)
    held = sum(j["phase"] == "held" for j in current)
    label = "自动订阅已开启" if auto else "自动订阅已暂停"
    waiting = sum(r["standard_available"] and r["id"] in eligible for r in records)
    return dict(resident=True, standard=True, phase="armed", av="", automatic=auto, waiting=waiting,
                message=f"标准库 · {label} · 待匹配 {waiting} · 处理中 {len(current) - held} · 待核对 {held}")


def ready(job):
    return (enabled() and read(job["run"])["revision"] == job["revision"]
            and read(job["run"])["phase"] == "checking")


def enrolled(history=None):
    # Existing unbound subscriptions came from a read-only historical allowlist.
    # New subscriptions join only when their download checkbox was selected.
    opted_out = root() / "manual-only"
    manual = set(json.loads(opted_out.read_bytes())) if opted_out.exists() else set()
    return (trial.eligible_ids() | {j["av"] for j in (jobs() if history is None else history)
                                   if not j.get("automatic") and not j.get("upgrade")}) - manual


def set_enrollment(av, enabled_for_title):
    if not enabled():
        return
    with trial.LOCK:
        path = root() / "manual-only"
        manual = set(json.loads(path.read_bytes())) if path.exists() else set()
        if enabled_for_title:
            manual.discard(av)
        else:
            manual.add(av)
        write(path, sorted(manual))
