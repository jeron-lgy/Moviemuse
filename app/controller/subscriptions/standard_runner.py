"""Resident standard-library execution. Resume only the bindings in our journal."""
from __future__ import annotations

import math
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi import HTTPException

from . import trial, resident
from .release import archive_source
from ..jellyfin.library import jellyfin_auth_headers
from ..jellyfin.playback import JellyfinPlayback
from ..postprocessing import standard
from ..postprocessing.instant_play import metadata_receipt, check_av1_streams
from ..postprocessing.standard import require
from ..worker_binding import matches_node, matches_receipt
from ...shared.compute_protocol import VERSION
from ...shared.av1_sampling import POLICY

SEED = {"uploading", "stalledUP", "forcedUP", "queuedUP"}


def completed_download(row):
    if (not row or row.get("progress") != 1 or row.get("amount_left") != 0
            or not row.get("size") or row.get("completed") != row["size"]):
        return False
    if row.get("state") in SEED:
        return True
    # Reaching qB's effective ratio limit can stop a completed torrent before
    # indexing. Require independent piece evidence. Never change qB's policy.
    proof = row.get("piece_check") or {}
    limit, ratio, reported = row.get("max_ratio"), row.get("ratio"), proof.get("share_ratio")
    return (row.get("state") in ("stoppedUP", "pausedUP")
            and all(type(n) in (float, int) and math.isfinite(n) for n in (limit, ratio, reported))
            and 0 < limit <= min(ratio, reported) and proof.get("total_size") == row["size"]
            and type(proof.get("pieces_num")) is int and proof["pieces_num"] > 0
            and proof["pieces_num"] == proof.get("pieces_have"))


@contextmanager
def playback(config, job, slot):
    jf = config["jellyfin"]
    with httpx.Client(base_url=jf["url"], headers=jellyfin_auth_headers(jf), timeout=30) as client:
        uid, = [u["Id"] for u in client.get("/Users").raise_for_status().json() if u["Name"] == jf["username"]]
        require(trial.library_scope(client.get("/Library/VirtualFolders").raise_for_status().json()),
                "媒体库目录范围变化")
        yield JellyfinPlayback(client, job["av"], str(slot.target), uid)


def get_torrent(client_service, config, job):
    digest = job["hash"]
    endpoint = config["qbittorrent"].get("url", trial.QB).rstrip("/")
    def query(client, method):
        rows = client.get(endpoint + "/api/v2/torrents/info", params={"hashes": digest}).raise_for_status().json()
        if not rows:
            return None
        row, = rows
        trial.validate_torrent(row, job)
        require(row["private"], "非私有下载")
        if row["state"] in ("stoppedUP","pausedUP"):
            row["piece_check"] = client.get(endpoint + "/api/v2/torrents/properties",
                                             params={"hash":digest}).raise_for_status().json()
        return row
    return client_service.with_qbittorrent_client(endpoint, config["qbittorrent"], query, timeout=15)


def seed_receipt(client, config, job, slot):
    return check_seed_row(get_torrent(client, config, job), job, slot)


def check_seed_row(row, job, slot):
    if not completed_download(row):
        raise ConnectionError("下载器尚未确认完整原片")
    require(row["completed"] == row["size"] and bool(row["content_path"])
            and slot.source.is_relative_to(Path(row["content_path"]))
            and slot.source.lstat().st_size == job["size"], "原下载路径或大小变化")


class LibraryJob:
    def __init__(self, services, torrent_client, compute, dispatch, job):
        self.services = services
        self.post = services.postprocess()
        self.sub = services.subscriptions()
        self.torrent_client = torrent_client
        self.compute = compute
        self.dispatch = dispatch
        self.job = job
        self.config = trial.check_settings(services, job)
        self.av, self.task, self.digest = job["av"], job["task"], job["hash"]

    def step(self, phase, message, **changes):
        changes.setdefault("retry_at", 0)
        trial.update(self.job, phase, message=message, failures=0, **changes)

    def event(self, stage, message, **detail):
        self.post.add_event(self.task, "info", stage, message, detail)

    def row(self):
        return next((a for a in self.sub.get_subscribed_av() if a["id"] == self.av), {})

    def owned(self):
        job = self.job
        current = resident.read(job["run"])
        task = self.post.get_task(self.task)
        row = self.post.get_qb_torrent(self.digest) or {}
        require(current["revision"] == job["revision"] and task and task["task_type"] == "subscription"
                and task["av_id"] == self.av and task["torrent_hash"] == self.row().get("qb_hash") == self.digest
                and row.get("task_id") == self.task and row["av_id"] == self.av
                and row["category"] == "moviemuse-new" and trial.standard_tags_match(row.get("tags"), job),
                "任务与订阅或 qB 绑定不符")
        return task

    def torrent(self):
        return get_torrent(self.torrent_client, self.config, self.job)

    def confirm(self):
        """POST may have succeeded before the connection or process died. GET only."""
        row = self.torrent()
        if not row:
            if time.time() - self.job["started"] > 180:
                self.step("held", "未找到已提交的哈希，需核对，不自动重发")
            return
        task = self.post.get_task(self.task)
        binding = self.post.get_qb_torrent(self.digest)
        av = self.row()
        require(task and task["task_type"] == "subscription" and task["av_id"] == self.av
                and task["status"] in ("mteam_searching", "torrent_pushed")
                and task["torrent_hash"] in ("", self.digest)
                and av and av.get("qb_hash", "") in ("", self.digest)
                and (not binding or binding["task_id"] == self.task), "拒绝重绑旧任务")
        if not binding or not task["torrent_hash"]:
            self.post.bind_qb_torrent(task_id=self.task, av_id=self.av, torrent_hash=self.digest,
                category=row["category"], tags=row["tags"], save_path=row["save_path"])
        self.sub.update_av_download(self.av, dict(download_status="downloading", qb_hash=self.digest,
                                    mteam_torrent_id=task.get("data",{}).get("selected_torrent_id",""),
                                    mteam_torrent_title=task.get("data",{}).get("selected_torrent_title",""),
                                    downloaded_at=self.job["started"], download_message="已核对原 qB 回执"))
        self.step("downloading", "已核对原 qB 回执")

    def verify(self, slot):
        self.owned()
        check_seed_row(self.torrent(),self.job,slot)

    def tick(self):
        job = self.job
        phase = job["phase"]
        if phase in ("adding", "confirming"):
            return self.confirm()
        task = self.owned()
        if phase == "downloading":
            require(task["status"] in ("torrent_pushed", "downloading"), "下载任务状态变化")
            return trial.poll(job, self.services, task, self.torrent_client, self.config)
        slot, product = standard.paths(job)
        if phase == "processing" and task["status"] != "completed":
            return self.worker(slot, product, task)
        if phase in ("processing", "publish") and task.get("error_code") and task["data"].get("subtitle_failure"):
            return self.step("held", "原片可播，字幕失败。请在任务中心补做字幕，完成后自动复查",
                             resume="processing", subtitle_hold=task["data"].get("subtitle_job_id"))
        if phase == "publish" and job.get("original_caption") and not job.get("verified_decode"):
            return self.verify_decode(task, product)
        self.verify(slot)
        with playback(self.config, job, slot) as gate:
            if phase == "stage":
                require(not gate.lookup() and not os.path.lexists(product.parent), "已有播放条目或工作目录")
                record = standard.plan(slot, job)
                self.step("linking", "已核验原片，准备硬链接", record=record)
                phase = "linking"
            if phase == "linking":
                if not os.path.lexists(slot.target):
                    require(not gate.lookup(), "已有同番号播放条目")
                record = standard.expose(slot, job["record"])
                self.step("metadata", "原片已链接，等待原生 MDC-NG 和 Jellyfin", record=record,
                          linked_at=time.time(), notified=False)
                phase = "metadata"
            if phase == "metadata":
                return self.metadata(slot, product, gate, task)
            if phase == "processing":
                self.step("publish", "原片可播，字幕已生成，正在发布")
                phase = "publish"
            if phase == "publish":
                if not job.get("original_caption"):
                    return self.caption(slot, product, gate, task)
                return self.publish(slot, product, gate, task)
            if phase in ("commit", "indexing", "settling", "confirmed"):
                return self.settle(slot, product, gate)
            raise ValueError("未知标准库阶段")

    def metadata(self, slot, product, gate, task):
        job = self.job
        if not job["notified"]:
            gate.notify()
            self.step("metadata", job["message"], notified=True)
        record = standard.refresh(slot, job["record"])
        if record != job["record"]:
            self.step("metadata", job["message"], record=record)
        try:
            meta = metadata_receipt(slot.target, os.geteuid(), native=True)
        except (FileNotFoundError, ValueError, SyntaxError):
            if time.time() - job["linked_at"] > 600:
                self.step("metadata", "原片已链接，等待本片 NFO 和三张图片，将继续复查", retry_at=time.time()+120)
            return
        item = gate.lookup()
        if not item:
            # One retry for this physical directory per interval. Retrying each
            # missing item separately can postpone the library monitor indefinitely.
            last = max((max(j.get("linked_at", 0), j.get("last_notice", 0)) for j in resident.active()
                        if j["phase"] == "metadata"), default=job["linked_at"])
            if time.time() - last > 180:
                gate.notify()
                self.step("metadata", "等待 Jellyfin 确认原片", last_notice=time.time(), retry_at=time.time()+65)
            else:
                self.step("metadata", "等待 Jellyfin 确认原片", retry_at=time.time()+25)
            return
        require(item["codec"] == record["original_codec"] and item["size"] == job["size"], "原片识别异常")
        if item["title"] != meta["title"] or not item["poster"]:
            if time.time() - job.get("last_refresh", 0) > 90:
                gate.client.post("/Items/" + item["id"] + "/Refresh", params={
                    "metadataRefreshMode":"FullRefresh", "imageRefreshMode":"Default",
                    "replaceAllMetadata":"false", "replaceAllImages":"false"}).raise_for_status()
                self.step("metadata", "等待 Jellyfin 读取本片 NFO 和海报", last_refresh=time.time())
            return
        record.update(item=item["id"], metadata=meta)
        record = standard.refresh(slot, record)
        self.post.update_qb_torrent(self.digest, status="downloaded", completed_at=time.time())
        require(self.sub.update_av_download(self.av, dict(download_status="processing",
                download_message="原片可播，等待 AV1")), "订阅已变化")
        if task["status"] == "downloading":
            require(not os.path.lexists(product.parent) and self.post.update_task(self.task, expected_status="downloading",
                    input_path=str(slot.source), output_path=str(product), needs_subtitle=True,
                    status="waiting_worker", data={"instant_play":record}), "任务变化，未派发")
            self.event("playback_original", "原片可播，原生刮削验收通过", item=item["id"], run=job["run"])
        else:
            require(task["data"]["instant_play"]["owner"] == record["owner"], "非本次文件交接")
        self.step("processing", "原片可播，等待 Worker", record=record)

    def worker(self, slot, product, task):
        job = self.job
        if (task["status"] == "failed" and task["error_code"] == "worker_interrupted"
                and not task["data"].get("interrupted_attempt")):
            return self.requeue_interrupted(slot, product, task)
        if task["status"] in ("failed","cancelled","conflict","ignored","expired"):
            return self.step("held", "Worker 任务已停止，保留原片，请核对任务中心", resume="processing")
        if task["status"] not in ("waiting_worker", "ready_to_run"):
            return
        data = task["data"]
        pending = data.get("pending_subtitle_for")
        receipt = data.get("worker_done") or {}
        resume = bool(pending and pending == data.get("worker_job_id") == receipt.get("job_id")
                      and receipt.get("task_id") == task["id"] and receipt.get("output_sha256")
                      and receipt.get("worker_id") == job["worker"] == data.get("worker_id")
                      and task["needs_subtitle"] and not data.get("subtitle_job_id"))
        require(task["input_path"] == str(slot.source) and task["output_path"] == str(product)
                and (resume or (not pending and not data.get("worker_job_id")))
                and not task["error_code"], "已有派发，拒绝重发")
        from ..postprocessing.queue import effective_postprocess_worker_limit
        settings = self.post.get_settings()
        capacity = effective_postprocess_worker_limit(settings, {})
        busy = self.post.list_tasks(statuses=["dispatching","sent_to_worker","transcoding","worker_done",
            "transcode_validating","subtitle_processing","subtitle_validating","version_validating"], limit=capacity)
        if len(busy) >= capacity:
            return
        status = self.compute.status()
        if not status.get("online") or status.get("compute_enabled") is False:
            return
        if not job.get("worker") and resident.production() and status.get("worker_id") and not resume:
            self.step("processing", "已绑定算力端", worker=status["worker_id"])
        require(status.get("worker_id") == job["worker"], "Worker 身份已变")
        if status.get("protocol_version") and "av1_smart_decode" not in status.get("capabilities", []):
            return self.step("processing", "等待 Windows 更新验收能力", retry_at=time.time()+30)
        if len(busy) >= effective_postprocess_worker_limit(settings, status):
            return
        self.verify(slot)
        updated = standard.refresh(slot, job["record"])
        if updated != job["record"]:
            self.step("processing", "缓存迁移后已重新核对原片和刮削文件", record=updated)
        if resume:
            # Dispatch revalidates the complete product against the original receipt.
            require(product.is_file() and not product.is_symlink() and product.parent.resolve() == product.parent,
                    "待补字幕的计算目录或视频已变化")
            return self.dispatch(self.task)
        if task["data"].get("interrupted_attempt"):
            standard.check_interrupted_directory(product, task["data"]["interrupted_attempt"]["parts"])
        else:
            require(product.parent.parent.resolve(strict=True) == product.parent.parent and not os.path.lexists(product.parent),
                    "已存在计算目录，拒绝复用")
        self.dispatch(self.task)

    def requeue_interrupted(self, slot, product, task):
        """A restarted Worker explicitly marked this attempt terminal before publication."""
        from ..worker_results import worker_snapshot, worker_job_matches_task
        from ..path_mapping import rewrite_backend_path_to_console

        data = task["data"]
        previous = data.get("worker_result") or {}
        versions = self.post.list_versions(self.av)
        clean = not versions
        if self.job.get("upgrade"):
            clean = (not any(v.get("metadata",{}).get("task_id") == self.task for v in versions)
                     and (self.post.active_version(self.av) or {}).get("id") == self.job["upgrade"]["version"])
        require(task["status"] == "failed" and task["error_code"] == "worker_interrupted"
                and task["input_path"] == str(slot.source) and task["output_path"] == str(product)
                and not data.get("interrupted_attempt") and not data.get("worker_done")
                and data.get("instant_play", {}).get("owner") == self.job["record"]["owner"]
                and previous.get("id") and previous["id"] == data.get("worker_job_id")
                and previous.get("error_code") == "worker_interrupted" and previous.get("status") == "failed"
                and not previous.get("output_sha256") and clean,
                "中断任务归属不符")
        status = self.compute.status()
        if not status.get("online"):
            return
        require(status.get("worker_id") == self.job["worker"] == data.get("worker_id"), "Worker 身份已变")
        jobs, complete = worker_snapshot(self.compute, status)
        if not complete:
            return
        related = [w for w in jobs if w.get("task_id") == self.task]
        require(len(related) == 1 and worker_job_matches_task(related[0], task)
                and related[0].get("status") == "failed" and related[0].get("error_code") == "worker_interrupted"
                and not related[0].get("publication") and not related[0].get("output_sha256")
                and related[0].get("temporary_path") == previous.get("temporary_path")
                and rewrite_backend_path_to_console(related[0]["output_path"]) == str(product),
                "中断执行回执不符")
        self.verify(slot)
        standard.refresh(slot, self.job["record"])
        parts = {}
        if previous.get("temporary_path"):
            partial = Path(rewrite_backend_path_to_console(previous["temporary_path"]))
            require(partial.parent == product.parent, "中断临时文件目录异常")
            if os.path.lexists(partial):
                parts[partial.name] = standard.file_identity(partial)
        standard.check_interrupted_directory(product, parts)
        if self.post.update_task(self.task, expected_status="failed", expected_updated_at=task["updated_at"],
                                 status="waiting_worker", error_code="", error_message="",
                                 data={"worker_job_id":"", "worker_payload":{}, "worker_result":{},
                                       "callback_token_hash":"", "worker_sync":{},
                                       "interrupted_attempt":{"id":previous["id"], "parts":parts}}):
            self.event("playback_worker_interrupted", "Worker 重启前未发布成品，保留临时文件，原任务重新排队")
            self.step("processing", "原片可播，Worker 重启后等待重新转码", retry_at=0)

    def decode_binding(self, task, product):
        data = task["data"]
        receipt = data.get("worker_done") or {}
        attempt = data.get("worker_job_id") or ""
        digest = receipt.get("output_sha256") or ""
        require(task["status"] == "completed" and not task.get("error_code")
                and task["id"] == self.task == receipt.get("task_id")
                and data.get("worker_id") == self.job["worker"] and matches_receipt(task, receipt)
                and attempt == receipt.get("job_id") and re.fullmatch("[a-f0-9]{32}", attempt)
                and re.fullmatch("[a-f0-9]{64}", digest)
                and data.get("instant_play", {}).get("run") == self.job["run"]
                and str(product) == task["output_path"] and product.resolve(strict=True) == product,
                "成品验收归属不符")
        return dict(protocol_version=VERSION, worker_id=self.job["worker"], task_id=self.task,
                    job_id=attempt, output_sha256=digest, size=standard.file_identity(product)["size"])

    def caption(self, slot, product, gate, task):
        """A valid subtitle belongs on the original immediately, even if the compute node is offline."""
        job = self.job
        if not job.get("cache_pending") and (standard.source_changed(slot.source, job["record"])
                or slot.target.parent.stat().st_ino != job["record"]["folder"]):
            return self.step("publish", "检测到缓存迁移，正在核对原片和字幕归属", cache_pending=True)
        record = standard.refresh(slot, job["record"])
        receipt = standard.rebind_caption(slot, job["record"], record, job.get("early_caption"))
        if job.get("cache_pending") or record != job["record"] or receipt != job.get("early_caption"):
            self.step("publish", "原片缓存迁移核对通过", record=record, early_caption=receipt, cache_pending=False)
        item = gate.lookup(record["item"])
        if not item:
            return self.step("publish", "等待 Jellyfin 原片条目", retry_at=time.time()+15)
        require(item["codec"] == record["original_codec"] and item["size"] == job["size"]
                and task["input_path"] == str(slot.source), "原片识别异常")
        binding = self.decode_binding(task, product)
        prior = job.get("early_caption")
        if not prior or not prior.get("published"):
            try:
                duration = check_av1_streams(slot.source, product, align_caption=True)
                _, _, digest = standard.accepted(self.post, task, job, product, original_duration=duration)
            except ValueError as exc:
                if str(exc) not in ("字幕超出原片时间轴", "原片字幕时间轴不匹配") or prior:
                    raise
                return self.step("publish", "原片字幕时间轴不匹配，随 AV1 发布",
                                 original_caption={"deferred": True})

            def checkpoint(receipt):
                self.step("publish", "字幕暂存完成，准备发布", record=record,
                          early_caption=dict(receipt, task=self.task, output=binding["output_sha256"]))

            proof = slot.publish_caption(record, product.with_suffix(".zh-CN.srt"), digest, checkpoint, prior)
            prior = dict(proof, task=self.task, output=binding["output_sha256"], published_at=time.time())
            self.step("publish", "字幕已发布，等待 Jellyfin 识别原片字幕", record=record, early_caption=prior)
            self.event("original_caption_published", "原片字幕已发布", digest=digest, item=item["id"])
        require(prior["task"] == self.task and prior["output"] == binding["output_sha256"],
                "字幕归属与原片不匹配")
        slot._caption_check(record, prior, prior["digest"])
        proof = gate.subtitle_proof(item, prior["digest"])
        if proof:
            self.step("publish", "Jellyfin 已确认原片字幕，等待 AV1 验收", record=record,
                      original_caption=dict(proof, at=time.time()))
            self.event("original_caption_confirmed", "Jellyfin 已确认原片字幕可读取", **proof)
            return
        now = time.time()
        if now - job.get("caption_notify", 0) >= 90:
            gate.notify(record["item"])
            self.step("publish", "字幕已发布，等待 Jellyfin 识别原片字幕", caption_notify=now, retry_at=now+5)
        elif now - prior["published_at"] >= 600:
            self.step("held", "原片字幕已发布，Jellyfin 尚未确认可读取", resume="publish")
        else:
            self.step("publish", "字幕已发布，等待 Jellyfin 识别原片字幕", retry_at=now+10)

    def verify_decode(self, task, product):
        binding = self.decode_binding(task, product)
        binding["policy"] = POLICY
        status = self.compute.status()
        if not status.get("online") or status.get("compute_enabled") is False:
            return self.step("publish", "原片可播，等待 Windows 上线验收", retry_at=time.time()+45)
        require(matches_node(task, self.compute, status), "验收设备身份变化")
        if "av1_smart_decode" not in status.get("capabilities", []):
            return self.step("publish", "原片可播，等待算力端更新验收能力", retry_at=time.time()+45)
        try:
            result = self.compute.post(f"/api/transcode/jobs/{binding['job_id']}/verify-av1", binding, timeout=15)
        except HTTPException as exc:
            if exc.status_code in {502, 503, 504}:
                raise ConnectionError("等待算力端恢复") from exc
            raise
        require(all(result.get(k) == v for k, v in binding.items()), "算力端验收回执不匹配")
        state = result.get("status")
        fields = {k:result[k] for k in ("status","mode","decoder","progress","reason","fallback",
                                        "sample_decoder","samples","seconds","frames") if k in result}
        mode = fields.get("mode")
        if state in ("running", "busy", "retry"):
            detail = {"full":"全片复核", "sample":"分段抽检", "checksum":"核对成品摘要"}.get(mode,"验收 AV1")
            label = {"running": "Windows 正在" + detail, "busy": "等待 Windows 验收队列",
                     "retry": "等待 Windows 重新读取成品"}[state]
            return self.step("publish", label, decode_progress=fields,
                             retry_at=time.time()+(6 if state == "running" else 20))
        if state == "failed":
            self.event("av1_decode_failed", "Windows 验收失败，保留原片和已发布字幕", **fields)
            return self.step("held", "解码或摘要验收失败，保留原片和已发布字幕", decode_progress=fields)
        samples = fields.get("samples") or []
        require(state == "verified" and fields.get("progress") == 1
                and ((mode == "full" and fields.get("decoder") == "cpu" and fields.get("frames", 0) > 0)
                     or (mode == "sample" and not fields.get("reason")
                         and fields.get("decoder") in ("cpu","nvdec","qsv","vaapi","d3d11va")
                         and len(samples) in (1,3) and all(s.get("frames",0) > 0 for s in samples))),
                "算力端验收回执不匹配")
        label = "Windows " + ("全片复核" if mode == "full" else "分段抽检") + "通过"
        self.step("publish", label + "，等待空闲切换", verified_decode=dict(binding, **fields))
        self.event("av1_decode_verified", label, **fields)

    def publish(self, slot, product, gate, task):
        job = self.job
        proof = job["verified_decode"]
        require(proof.get("status") == "verified"
                and all(proof.get(k) == v for k,v in self.decode_binding(task, product).items()),
                "算力端验收回执不匹配")
        record = standard.refresh(slot, job["record"])
        receipt = standard.rebind_caption(slot, job["record"], record, job.get("early_caption"))
        if record != job["record"] or receipt != job.get("early_caption"):
            self.step("publish", "切换前核对缓存迁移通过", record=record, early_caption=receipt)
        item = gate.lookup(record["item"])
        if not item or not gate.idle(item["id"]):
            return self.step("publish", "等待播放空闲再切换", retry_at=time.time()+30)
        require(task["input_path"] == str(slot.source), "计算源变化")
        digest, size, caption = standard.accepted(self.post, task, job, product, decode=proof)
        early = job.get("early_caption")
        if early:
            require(early["task"] == self.task and early["output"] == digest and early["digest"] == caption
                    and job["original_caption"]["digest"] == caption
                    and job["original_caption"]["item"] == record["item"], "字幕归属与原片不匹配")
            if not gate.subtitle_proof(item, caption):
                return self.step("publish", "重新确认原片字幕", original_caption=None, retry_at=time.time()+10)
        else:
            require(job["original_caption"].get("deferred"), "原片字幕尚未核对")
        before = {}

        def idle():
            self.verify(slot)
            standard.source_proof(slot.source, record["sha256"])
            current = gate.lookup(record["item"])
            require(current and current["codec"] == record["original_codec"] and current["size"] == job["size"],
                    "播放条目变化")
            before.update(current)
            return gate.idle(record["item"])

        def checkpoint(change):
            self.step("commit", "已记录回退路径，准备切换", change=change, record=record, before=before,
                      product_size=size, switch_at=time.time())

        if slot.switch(record, product, digest, idle, subtitle_digest=caption, checkpoint=checkpoint,
                       verified_decode=proof, published_caption=early):
            self.event("playback_switched", "AV1 已切换，等待单片刷新")
            # A successful local rename just changed both ctimes. Avoid a duplicate
            # whole-file read before notifying Jellyfin. On crash the durable
            # checkpoint still takes the full recover_switch path. settle() always
            # rechecks both digests before releasing the rollback link.
            if (standard.file_identity(slot.source) == record["identity"]
                    and standard.file_identity(slot.target) == job["change"]["product"]):
                record["source_ctime"] = slot.source.lstat().st_ctime_ns
                job["change"]["product_ctime"] = slot.target.lstat().st_ctime_ns
            self.settle(slot, product, gate)

    def settle(self, slot, product, gate):
        job = self.job
        record = job["record"]
        if job["phase"] != "confirmed":
            # Jellyfin commonly needs a minute. Don't re-read several GB on every poll.
            if job["phase"] == "indexing" and time.time() - job["switch_at"] < 300:
                probe = gate.lookup(record["item"])
                if not (probe and probe["codec"] == "av1" and probe["size"] == job["product_size"]
                        and str(slot.target.with_suffix(".zh-CN.srt")) in probe["subtitles"]):
                    return
            record, change = standard.recover_switch(slot, record, job["change"], job["phase"] == "settling")
            if change is None:
                return self.step("publish", "切换前中断，原片完整，重新验收")
            if job["phase"] == "commit":
                gate.notify(record["item"])
                self.step("indexing", "等待 Jellyfin 识别 AV1 和简中字幕", record=record, change=change,
                          switch_at=time.time())
            item = gate.lookup(record["item"])
            proof = gate.subtitle_proof(item, change["subtitle_digest"]) if item and item["codec"] == "av1" else None
            if not (item and item["codec"] == "av1" and item["size"] == job["product_size"]
                    and proof):
                if (job["phase"] == "indexing" and time.time() - job["switch_at"] > 300
                        and gate.idle(record["item"]) and slot.settle(record, change, rollback=True)):
                    self.step("held", "媒体探测超时，已恢复原片")
                    self.event("playback_rollback", "已恢复原片")
                    gate.notify(record["item"])
                return
            if job["phase"] != "settling":
                self.step("settling", "Jellyfin 已确认 AV1 和字幕，正在核对做种源", record=record, change=change,
                          final_caption=dict(proof, at=time.time()))
                self.event("av1_caption_confirmed", "Jellyfin 已确认 AV1 字幕可读取", **proof)
            if not change["settled"] and not slot.settle(record, change):
                return
            self.step("confirmed", "正在登记播放版本", record=record)
        item = gate.lookup(record["item"])
        require(item and item["codec"] == "av1" and item["size"] == job["product_size"], "最终条目不匹配")
        version = self.post.active_version(self.av)
        require(version and version["metadata"]["task_id"] == self.task
                and version["path"] in (str(product), str(slot.target)), "活动版本归属异常")
        now = time.time()
        meta = {"worker_output": str(product)}
        task = self.owned()
        profile = task["data"].get("release_profile")
        if profile:
            meta["release_profile"] = archive_source(profile, record, job["source"], job["size"])
            meta["release_profile"]["generated_zh"] = True
        if job.get("verified_decode"):
            meta["verified_decode"] = job["verified_decode"]
        self.post.update_version(version["id"], path=str(slot.target), metadata=meta)
        require(self.sub.update_av_download(self.av, dict(status="in_library", library_status="in_library",
            library_checked_at=now, library_confirmed_at=now, library_confirmation_source="jellyfin",
            jellyfin_item_id=item["id"], jellyfin_item_name=item["title"], jellyfin_path=str(slot.target),
            download_status="completed", download_message="已确认 AV1 和中文字幕，保留原片做种")), "订阅已变化")
        preserved = all(job["before"][k] == item[k] for k in ("position","favorite","played"))
        self.event("playback_confirmed", "已确认同路径 AV1", item=item["id"], preserved=preserved)
        self.step("done", "已入标准库，保留原片做种")
