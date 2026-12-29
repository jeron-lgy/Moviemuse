"""Presentation of managed playback progress. Stored Worker completion is only one milestone."""
from __future__ import annotations

import math


def _percent(value):
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1:
        return min(99, int(value * 100))
    return None


def snapshot(job, task):
    data = task.get("data") or {}
    status = task["status"]
    phase = job["phase"]
    held = phase == "held"
    state = job.get("resume", phase) if held else phase
    finished = phase == "done"
    switching = state in ("commit","indexing","settling","confirmed","done")
    generated = bool(status == "completed" and not data.get("subtitle_failure") and not task.get("error_code"))
    linked = bool(job.get("record", {}).get("item"))
    transcode = bool(data.get("worker_done") and status not in ("transcode_validating","worker_done"))
    subtitle = data.get("subtitle_status") or {}
    worker = (data.get("worker_sync") or {}).get("progress") or {}
    verified = job.get("verified_decode") or {}
    decode = verified or job.get("decode_progress") or {}
    caption = job.get("original_caption") or {}
    early = job.get("early_caption") or {}
    published = bool(early.get("published"))
    confirmed = bool(caption.get("item"))
    final_caption = job.get("final_caption") or {}
    playback_caption = final_caption if switching else caption
    # The account may remember an explicit "off" selection. Never override it.
    manual_selection = bool(playback_caption.get("item") and playback_caption.get("selected") is False)
    upgrade = bool(job.get("upgrade"))
    stages = []

    def add(key, name, done, active="", note="", progress=None):
        pending = "running" if active and active != "waiting" else ("waiting" if active else "pending")
        stages.append(dict(key=key, name=name, state="done" if done else pending,
                           text=(note or "已完成") if done else "等待中" if active == "waiting" else active or "待开始",
                           percent=100 if done else _percent(progress) if active else None))

    downloaded = state not in ("checking","adding","confirming","downloading")
    add("download", "下载", downloaded, "下载中" if state == "downloading" else "等待推送",
        "已完成", data.get("qb_progress"))
    add("original", "片源核对" if upgrade else "原片播放", linked,
        {"linking":"建链中","metadata":"识别中","stage":"核验中"}.get(state, ""),
        "已核对" if upgrade else "可播放")
    if ((job.get("upgrade") or {}).get("manual") or {}).get("candidate_only"):
        active = stages[-1 if downloaded else 0]
        if held:
            active.update(state="held", text="待核对")
        if job.get("candidate_saved"):
            active.update(state="done", text="已核对", percent=100)
        return dict(stages=stages, active=active["key"], phase=phase, updated=job.get("updated", 0),
                    status="completed" if job.get("candidate_saved") else "failed" if held else "running",
                    message=job.get("message", ""), original=False, original_subtitles=False, published=False,
                    final_subtitles=False, manual_subtitle_selection=False, upgrade=True, candidate_only=True,
                    metadata_missing=[])
    encoding = {"waiting_worker":"waiting","ready_to_run":"waiting","dispatching":"派发中",
                "sent_to_worker":"已派发","transcoding":"编码中","worker_done":"核验中",
                "transcode_validating":"核验中"}.get(status, "")
    add("encode", "AV1 转码", transcode or generated, encoding, "已转码",
        worker.get("progress") if status == "transcoding" else None)
    translating = {"translating":"翻译中","queued":"waiting","translation_queued":"等待翻译",
                   "completed":"校验中"}.get(subtitle.get("status"), "识别中")
    add("generate", "字幕生成", generated,
        translating if status == "subtitle_processing" else "校验中" if transcode and not generated else "",
        "已生成", subtitle.get("progress"))
    deferred = caption.get("deferred") or upgrade
    add("caption", "字幕发布", confirmed or finished or deferred,
        "待识别" if published else "待发布" if generated else "",
        "可手动选" if manual_selection else "已识别" if finished else "原片已识别" if confirmed else "随片切换")
    if deferred and not finished:
        stages[-1].update(state="deferred",percent=None)
    mode = decode.get("mode","full" if verified else "")
    decoder = {"nvdec":"NVDEC","qsv":"QSV","d3d11va":"D3D11","vaapi":"VAAPI","cpu":"CPU"}.get(decode.get("decoder"), "")
    method = {"sample":"抽检", "full":"全片复核","checksum":"核对摘要"}.get(mode, "")
    method = " ".join(x for x in (decoder,method) if x)
    inspecting = state == "publish" and (confirmed or deferred)
    add("verify", "视频验收", bool(verified or switching),
        (method or "waiting") if inspecting else "", method or "已通过",
        decode.get("progress") if decode.get("status") == "running" else None)
    add("switch", "入库", finished, {"commit":"切换中","indexing":"识别中",
        "settling":"做种核对","confirmed":"登记中"}.get(state, "等待空闲" if verified else ""), "AV1 已确认")
    active = next((s for s in stages if s["state"] not in ("done","deferred")), stages[-1])
    if held:
        active["state"] = "held"
        active["text"] = "待核对"
    waiting = active["state"] == "waiting" or (active["key"] == "switch" and state == "publish")
    key = "completed" if finished else "failed" if held else "queued" if waiting else "running"
    text = job.get("message","")
    if state == "processing" and not held:
        text = ("原片可播" if not upgrade else "旧版可播") + " · " + active["name"] + " · " + active["text"]
    if manual_selection and not held:
        text = "简中可用，核对时未默认选中 · " + text
    elif confirmed and state == "publish" and not held:
        text = "原片字幕已识别 · " + text
    reasons = {"new_profile":"编码配置或解码环境首次核验", "sample_error":"抽检异常",
               "unknown_fps":"缺少帧率信息", "busy":"硬件解码繁忙", "unavailable":"硬件解码不可用"}
    reason = reasons.get(decode.get("reason")) or reasons.get(decode.get("fallback"), "")
    if reason and active["key"] in ("verify","switch"):
        text += " · " + reason
    return dict(stages=stages, active=active["key"], status=key, message=text, updated=job.get("updated",0),
                original=linked, original_subtitles=confirmed, published=published or finished,
                final_subtitles=bool(final_caption), manual_subtitle_selection=manual_selection,
                upgrade=upgrade, phase=phase,
                metadata_missing=((job.get("record") or {}).get("metadata") or {}).get("missing", []))


def attach(tasks, jobs):
    from .resident import RESUMABLE

    by_id = {j["task"]:j for j in jobs if j.get("task") and j.get("hash")
             and (j["phase"] != "skipped" or j.get("candidate_saved"))}
    subtitle_ids = set()
    for task in tasks:
        job = by_id.get(task["id"])
        if not job or task.get("av_id") != job["av"] or task.get("torrent_hash") != job["hash"]:
            continue
        task["standard_progress"] = snapshot(job, task)
        task["standard_resume"] = (job["phase"] == "held" and job.get("resume") in RESUMABLE
                                   and task["status"] not in {"failed", "cancelled", "conflict", "ignored", "expired"})
        subtitle_id = (task.get("data") or {}).get("subtitle_job_id")
        if subtitle_id:
            subtitle_ids.add(subtitle_id)
    return subtitle_ids
