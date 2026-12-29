"""Upgrades always use new downloads. Existing torrent bindings never move or change."""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

from . import resident, trial, release_policy
from .release import release_profile
from ..mteam_service import download_mteam_torrent
from ..postprocessing.qbittorrent import validate_standard_content
from ..postprocessing.standard import paths, require
from ..postprocess_service import TERMINAL_TASK_STATUSES
from ..torrents import torrent_info_hash


def policy_for(job):
    cfg = release_policy.load()
    manual = (job.get("upgrade") or {}).get("manual")
    if manual:
        from .manual_wash import mode_settings
        require(job["av"] not in cfg["settings"]["protect"] and manual["av"] == job["av"]
                and (job.get("phase", "checking") != "checking" or manual["revision"] == cfg["revision"]),
                "洗版策略或保护名单已变更")
        return mode_settings(cfg["settings"], manual["mode"])
    values = cfg["settings"]
    require(resident.automatic() and values["automatic"] and cfg["cohort"] and job.get("watch_id") == cfg["cohort"]
            and job["av"] not in values["protect"], "自动洗版已暂停或影片受保护")
    return values


def parent_binding(post, row, parent, *, manual=None):
    """Only the original journal, the materialized version and the enrolled subscription together grant scope."""
    slot, _ = paths(parent)
    av = parent["av"]
    version = post.active_version(av)
    record = parent["record"]
    meta = (version or {}).get("metadata") or {}
    profile = meta.get("release_profile") or {}
    if manual:
        require(not manual["candidate_only"] and parent["av"] == manual["av"]
                and parent["run"] == manual["parent"] and parent["revision"] == manual["parent_revision"]
                and (not profile or profile == manual["previous"]), "原版档案已变化")
        profile = manual["previous"]
    binding = post.get_qb_torrent(parent["hash"]) or {}
    change = parent.get("change") or {}
    require(parent["phase"] == "done" and (parent.get("watch_id") or manual) and version and row
            and row.get("id") == av and row.get("library_status") == "in_library"
            and not (row.get("wash") or {}).get("task_id")
            and row.get("qb_hash") == parent["hash"] == profile.get("torrent_hash") == record["hash"]
            and binding.get("task_id") == parent["task"] and trial.standard_tags_match(binding.get("tags"), parent)
            and binding.get("category") == "moviemuse-new" and binding.get("av_id") == av
            and version.get("generated_by") == "moviemuse" and version["codec"] == "av1"
            and version["has_chinese_subtitle"] and version["av_id"] == av
            and version["path"] == str(slot.target) == record["path"] == row.get("jellyfin_path")
            and record["item"] == row.get("jellyfin_item_id") == parent["final_caption"]["item"]
            and parent["final_caption"]["digest"] == change.get("subtitle_digest")
            and meta.get("task_id") == parent["task"]
            and parent["verified_decode"]["output_sha256"] == change.get("digest") == meta.get("output_sha256")
            and profile.get("torrent_id") and profile.get("source_sha256") == record["sha256"]
            and profile.get("height") and profile.get("width") and record["owner"],
            "原版接管记录不完整，拒绝洗版")
    return dict(version, metadata=dict(meta, release_profile=profile))


def choose(av, results, config, values, previous, state, seen):
    manual = (state.get("upgrade") or {}).get("manual")
    if manual:
        from .manual_wash import decisions_for
        decisions = decisions_for(av, results, values, previous, manual["mode"], manual["candidate_only"])
    else:
        decisions = release_policy.evaluate(av, results, values, previous, upgrade=True)
    suffix = PurePosixPath((previous or {}).get("source_filename", "")).suffix.lower()
    for decision in decisions:
        if not decision["allowed"]:
            continue
        item = decision["item"]
        if not re.search(r"(?<![A-Z0-9])"+re.escape(av["id"])+r"(?![A-Z0-9])", str(item.get("title","")), re.I):
            continue
        torrent_id = decision["profile"]["torrent_id"]
        if manual and torrent_id != manual["selected"]:
            continue
        if torrent_id in seen or not re.fullmatch("[0-9]{1,20}",torrent_id):
            continue
        blob, _ = download_mteam_torrent(torrent_id,config,single_trial=True)
        try:
            filename = validate_standard_content(blob,state)
            if manual and not re.search(r"(?<![A-Z0-9])"+re.escape(av["id"])+r"(?![A-Z0-9])",
                                        PurePosixPath(filename).name, re.I):
                continue
            if ((not (manual and manual["candidate_only"]) and PurePosixPath(filename).suffix.lower() != suffix)
                    or re.search(r"(?i)(?:^|[._ -])(?:sample|trailer|cd[0-9]|part[0-9])\b",filename)):
                continue
            p = release_policy.classify(release_profile(item,filename),values)
            p["torrent_hash"] = torrent_info_hash(blob)
            if (not p["torrent_hash"] or p["label"] != release_policy.tier_name(decision["profile"])
                    or p["torrent_hash"] in state["excluded_hashes"]):
                continue
            if manual:
                from .manual_wash import check_offer
                ok, reason = check_offer(previous, p, values, manual["mode"], manual["candidate_only"])
            else:
                ok, reason = release_policy.verdict(previous,p,values)
            if ok:
                return blob,p,reason
        except (KeyError,TypeError,ValueError):
            continue
    return None


def enqueue(services, client, search, parent, *, manual=None):
    from .standard_runner import playback, seed_receipt
    from ..postprocessing.upgrade_files import inspect_current
    from .acquisition import subscription_download_lock

    candidate_only = bool(manual and manual["candidate_only"])
    av = manual["av"] if manual else parent["av"]
    post = services.postprocess()
    values = policy_for(dict(av=av, upgrade=dict(manual=manual)) if manual else parent)
    service = services.subscriptions()

    def current_av():
        if getattr(service, "download_blocked", lambda _: False)(av) is True:
            return None
        return next((r for r in service.get_subscribed_av() if r["id"] == av), None)

    row = current_av()
    if not row:
        return "removed"
    if candidate_only:
        version = post.active_version(av) or {"id": ""}
        previous = manual["previous"]
    else:
        version = parent_binding(post, row, parent, manual=manual)
        previous = version["metadata"]["release_profile"]
    history = post.tasks_for_av(av)
    if any(t["status"] not in TERMINAL_TASK_STATUSES for t in history):
        return "busy"
    seen = {str((t.get("data") or {}).get("selected_torrent_id")) for t in history}
    job = trial.available_state()
    require(job.get("resident") and job["phase"] == "armed", "标准库未启用")
    if manual:
        require(av not in job.get("excluded", []) or resident.production(), "演练环境不允许操作此影片")
    job.update(automatic=not manual, av=av, watch_id=parent.get("watch_id"), upgrade=dict(
        run=parent.get("run", ""), version=version["id"], hash=row.get("qb_hash", ""), item=row["jellyfin_item_id"]))
    if manual:
        job["upgrade"]["manual"] = manual
    config = trial.check_settings(services, job if candidate_only else parent)
    result = search(av,config,limit=20)
    items = result.get("results") or []
    if not items:
        return "empty" if result.get("connected") else "unavailable"
    if manual:
        from .manual_wash import verify_selection
        items = [verify_selection(manual, items)]
    chosen = choose(row,items,config,values,previous,job,seen)
    if not chosen:
        return "keep"
    blob,profile,reason = chosen
    if post.get_qb_torrent(profile["torrent_hash"]):
        return "existing"
    if not candidate_only:
        slot,_ = paths(parent)
        # Do not change the original subscription or any seed on a failed preflight.
        seed_receipt(client, config, parent, slot)
        with playback(config,parent,slot) as gate:
            item = gate.lookup(parent["record"]["item"])
            require(item and item["codec"] == "av1" and item["size"] == version["file_size"]
                    and gate.subtitle_proof(item,parent["change"]["subtitle_digest"]), "旧版条目或字幕无法核实")
        inspect_current(slot,parent)
    with subscription_download_lock(av), trial.LOCK:
        trial.guard_active(av)
        if manual:
            from .manual_wash import verify_anchor
            verify_anchor(services, manual)
        if (current_av() != row or policy_for(job) != values
                or (not candidate_only and parent_binding(post,row,parent,manual=manual)["id"] != version["id"])
                or any(t["status"] not in TERMINAL_TASK_STATUSES for t in post.tasks_for_av(av))):
            return "changed"
        trial.update(job,"checking",message="正在核对洗版候选",reason=reason)
        task = post.create_task(av_id=av, task_type="standard_upgrade", status="mteam_searching",
            source_version_id=version["id"], target_codec="av1", needs_subtitle=not candidate_only,
            data=dict(upgrade=job["upgrade"],release_profile=profile,
                      selected_torrent_id=profile["torrent_id"],selected_torrent_title=profile["title"]))
        trial.update(job,"checking",task=task["id"])
    try:
        qb = trial.download_config(services,job,task)
        client.add_new_trial(blob, qb, job, task["id"])
        trial.update(job,"confirming",message="核对独立候选下载，保留原版" if candidate_only else "核对本次洗版下载，旧版继续播放")
        post.add_event(task["id"],"info","upgrade_selected",reason)
        return "submitted"
    except Exception:
        if job["phase"] == "checking":
            post.update_task(task["id"],expected_status="mteam_searching",status="ignored",
                             error_code="upgrade_not_sent",error_message="未添加种子，保留旧版")
            trial.update(job,"skipped",message="未添加种子，保留旧版")
        elif job["phase"] == "adding":
            trial.update(job,"confirming",message="等待新种子回执，不重复推送")
        raise


def scan(services, client, search, minute):
    """One recheck per enrolled title per completed subscription scan. Never re-enroll historical records."""
    config = release_policy.load()
    if not search or not config["settings"]["automatic"] or not resident.automatic():
        return
    file = resident.root() / "upgrade-scan"
    state = json.loads(file.read_bytes()) if file.exists() else {}
    if state.get("minute") != minute:
        jobs = release_policy.eligible_jobs(resident.jobs(), config)
        state = dict(minute=minute,pending=[j["run"] for j in jobs],outcomes={})
        resident.write(file,state)
    if not state["pending"]:
        return
    run = state["pending"].pop(0)
    state["outcomes"][run] = "checking"
    resident.write(file,state)
    try:
        outcome = enqueue(services,client,search,resident.read(run))
    except Exception as exc:
        state["outcomes"][run] = type(exc).__name__
        raise
    else:
        state["outcomes"][run] = outcome
    finally:
        resident.write(file,state)
