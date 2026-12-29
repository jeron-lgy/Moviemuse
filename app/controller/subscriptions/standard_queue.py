"""Resident scheduling, limited to explicitly enrolled subscriptions and job IDs."""
import json
import logging
import os
import threading
import time

import httpx
from fastapi import HTTPException

from ...shared.runtime import local_now
from . import trial, resident
from .standard_runner import LibraryJob
from ..postprocessing.playback_metadata import MetadataConflict

LOG = logging.getLogger(__name__)


def indexing_pause(jobs, now):
    # Incoming files and their sidecars share Jellyfin's directory timer. After
    # a burst, leave time for MDC and a complete monitor delay before linking more.
    pending = [j["linked_at"] for j in jobs if j["phase"] == "metadata" and j.get("linked_at")]
    return bool(pending and (len(pending) >= 5 or now - min(pending) >= 90)
                and now - max(pending) < 150)


class StandardQueue:
    def __init__(self, services, client, compute, dispatch, acquire, schedule, search=None):
        self.services = services
        self.client, self.compute, self.dispatch = client, compute, dispatch
        self.acquire, self.schedule = acquire, schedule
        self.search = search
        self.threads = {}
        self.working = set()
        self.turns = {}
        self.next_scan = 0
        self.watch_minute = ""
        self.check_deletions = None
        self.started = time.time()
        self.next_history_review = self.started + 60
        self.last_error = ""
        self.lock = threading.Lock()
        self.draining = False
        self.reload_pending = False
        from .maintenance import Maintenance
        self.maintenance = Maintenance(self)

    def serve(self, recovery, stop):
        """One production owner for new downloads and dispatch. Never adopt old qB jobs."""
        from ..database_backups import backup_if_due
        startup = True
        next_backup = next_check = 0
        self.draining = self.reload_pending = False
        while not stop.is_set():
            try:
                post = self.services.postprocess()
                if startup:
                    recovery.recover_standard(resident.active())
                    startup = False
                self.tick()
                if not self.reload_pending and os.getenv("MOVIEMUSE_ACCEPTANCE") != "1":
                    if self.check_deletions and time.monotonic() >= next_check:
                        next_check = time.monotonic() + 300
                        self.run("library_check", self.check_deletions)
                    request = post.next_manual_run()
                    if request:
                        self.run("manual_batch", self.dispatch_requested, *request)
                if time.monotonic() >= next_backup:
                    next_backup = time.monotonic() + 60
                    self.run("backup", backup_if_due, post.db_file)
                if post.list_tasks(statuses=["sent_to_worker", "transcoding", "cancel_pending",
                                             "subtitle_processing"], limit=1):
                    self.run("receipts", self.collect, recovery)
            except Exception:
                LOG.exception("标准库轮询失败，保留任务并等待复查")
            stop.wait(3)
        self.reload_pending = True
        with self.lock:
            self.draining = True
            active = list(self.threads.values())
        deadline = time.monotonic() + 4
        for thread in active:
            thread.join(max(0, deadline - time.monotonic()))

    def dispatch_requested(self, task_id, version):
        from ..worker_results import worker_accepting
        from ..postprocessing.queue import effective_postprocess_worker_limit
        from ..postprocess_service import automation_since, task_in_automation_window
        post = self.services.postprocess()
        policy = post.get_settings()
        status = self.compute.status()
        if not worker_accepting(status) or post.active_worker_count() >= effective_postprocess_worker_limit(policy, status):
            return
        task = post.get_task(task_id)
        if not task or task["updated_at"] != version or task["data"].get("batch_run_at") != version:
            return
        if (not task_in_automation_window(task, automation_since(policy)) or task_id in post.dispatch_conflicts()
                or any(j.get("task") == task_id for j in resident.jobs())):
            post.update_task(task_id, expected_updated_at=version, data={"batch_run_at": None})
            return
        self.dispatch(task_id, expected_version=version)

    def collect(self, recovery):
        status = self.compute.status()
        recovery.sync_worker(status)
        recovery.poll_subtitles(status)

    def idle_for_reload(self):
        with self.lock:
            # The full decoder lives on the Worker. Drain short requests and
            # never interrupt the local copy/switch transaction.
            if "publish" in self.threads and self.threads["publish"].is_alive():
                return False
            self.draining = True
            return not any(t.is_alive() for t in self.threads.values())

    def run(self, key, fn, *args, run_id=None):
        with self.lock:
            if self.draining or run_id in self.working or (key in self.threads and self.threads[key].is_alive()):
                return False
            if run_id:
                self.working.add(run_id)
            def work():
                try:
                    fn(*args)
                except Exception as exc:
                    self.last_error = type(exc).__name__
                    LOG.error("标准库后台检查失败 %s %s", key, self.last_error)
                finally:
                    with self.lock:
                        self.working.discard(run_id)
            thread = threading.Thread(target=work, name="standard-" + key, daemon=True)
            self.threads[key] = thread
            thread.start()
            return True

    def scan(self):
        if not resident.automatic():
            return
        # First pass includes all eligible old records. Further passes follow the configured AV cron.
        service = self.services.subscriptions()
        schedule = resident.root() / "scan"
        scan = json.loads(schedule.read_bytes()) if schedule.exists() else {}
        now = local_now()
        minute = now.strftime("%Y-%m-%d %H:%M")
        if not scan or (scan.get("complete") and minute != scan["minute"]
                        and self.schedule.cron_matches(service.get_settings()["av_cron"], now)):
            scan = {"minute": minute, "seen": []}
            resident.write(schedule, scan)
        state = trial.available_state()
        history = resident.jobs()
        enrolled = resident.enrolled(history)
        blocked = {j["av"] for j in history if j["phase"] not in resident.TERMINAL} | set(scan["seen"])
        exclusions = getattr(service, "download_exclusions", dict)()
        if isinstance(exclusions, dict):
            blocked.update(exclusions)
        rows = sorted(service.get_subscribed_av(), key=lambda r: r.get("date") or "")
        row = next((r for r in rows if r["id"] not in blocked and r["id"] in enrolled
                    and trial.existing_allowed(r, state, enrolled)), None)
        if not row:
            if not scan.get("complete"):
                scan.update(complete=True, minute=minute)
                resident.write(schedule, scan)
            if self.search:
                from . import upgrades
                upgrades.scan(self.services, self.client, self.search, scan["minute"])
            return
        av = row["id"]
        try:
            job = trial.reserve(av, service, existing=True, services=self.services, automatic=True)
        except HTTPException as exc:
            if exc.status_code != 409:
                self.next_scan = time.time() + 120
                raise
        else:
            trial.execute(job, lambda: self.acquire(row, single_trial=job), self.services)
        scan["complete"] = False
        scan["seen"].append(av)
        resident.write(schedule, scan)

    def advance(self, job):
        try:
            if resident.read(job["run"])["revision"] != job["revision"]:
                return
            runner = LibraryJob
            if job.get("upgrade"):
                from .upgrade_runner import UpgradeJob
                runner = UpgradeJob
            runner(self.services, self.client, self.compute, self.dispatch, job).tick()
        except Exception as exc:
            current = resident.read(job["run"])
            if current["phase"] in resident.TERMINAL or current["phase"] == "held":
                return
            failures = current.get("failures", 0) + 1
            reason = type(exc).__name__
            retryable = isinstance(exc, (httpx.HTTPError, OSError, TimeoutError))
            if isinstance(exc, MetadataConflict) or isinstance(exc, ValueError) and str(exc) in (
                "文件身份或硬链接数已变化，拒绝替换", "原片摘要不符", "刮削文件内容变化",
                "任务与订阅或 qB 绑定不符", "不支持此原片编码", "原下载路径或大小变化",
                "qB 任务标识或下载目录不匹配，拒绝接管", "非私有下载",
                "已存在计算目录，拒绝复用", "播放目录归属标记不符", "不是本次任务的已验收成品",
                "成品验收归属不符", "验收设备身份变化", "算力端验收回执不匹配",
                "字幕归属与原片不匹配", "已有非本任务字幕，拒绝覆盖", "已发布字幕有变化",
                "暂存后无法核对播放目录", "切换后的文件归属发生变化", "托管播放目录或路径发生变化",
                "验收后原片或成品发生变化", "已确认的影片元数据发生变化", "主视频与完整番号不匹配",
                "自动洗版已暂停或影片受保护", "旧版视频或字幕已变化", "洗版路径或版本不匹配",
                "当前策略不允许替换", "拒绝重绑旧任务", "旧版托管任务不匹配", "新版本回执不匹配",
                "新版时长不同，保留旧版", "新版画面或音轨降级", "原片内容相同", "原版接管记录不完整，拒绝洗版",
                "原片识别异常", "Jellyfin 存在多个匹配条目", "Jellyfin 播放源不唯一或路径不一致", "媒体库目录范围变化", "播放目录不独占",
                "下载文件或新播放目录归属异常", "Jellyfin 条目身份或路径不一致", "字幕未验收",
                "字幕内容或时间轴异常", "字幕时间轴不一致", "AV1 编码、时长、画面尺寸或音轨验收失败"):
                reason = str(exc)
            if failures < 3 or retryable:
                trial.update(current, current["phase"], failures=failures, retry_at=time.time()+min(failures*15, 180),
                             message="等待重试 · " + reason)
                return
            trial.update(current, "held", message="待核对 · " + reason, resume=current["phase"])
            if current.get("task"):
                self.services.postprocess().add_event(current["task"], "warning", "playback_review", current["message"])

    def tick(self):
        now = time.time()
        accepting = resident.production() and os.getenv("MOVIEMUSE_ACCEPTANCE") == "1"
        if (not accepting and not self.reload_pending and self.search
                and (resident.root() / "wash-watches.json").exists()):
            from .manual_wash import scan_watches
            when = local_now()
            minute = when.strftime("%Y-%m-%d %H:%M")
            if self.watch_minute != minute:
                cron = self.services.subscriptions().get_settings().get("wash_cron") or "0 22 * * *"
                if not self.schedule.cron_matches(cron, when) or self.run(
                        "wash_watch", scan_watches, self.services, self.search, minute):
                    self.watch_minute = minute
        if not accepting and not self.reload_pending and resident.automatic() and now >= self.next_scan:
            self.next_scan = now + 20
            self.run("subscriptions", self.scan)
        lanes = {}
        active = resident.active()
        if not accepting:
            self.maintenance.tick(now, active)
            if (now >= self.next_history_review and not self.draining and not self.reload_pending
                    and resident.automatic_history_review()
                    and all(j["phase"] in ("held", "downloading", "metadata") for j in active)):
                from ..postprocessing.history_review import idle_review
                self.next_history_review = now + 300
                self.run("history_review", idle_review, self.services.postprocess(), self.compute,
                         os.getenv("MOVIEMUSE_WORKER_ID", "").strip())
        pause_links = indexing_pause(active, now)
        processing = [j["task"] for j in active if j["phase"] == "processing" and j.get("task")]
        states = self.services.postprocess().task_statuses(processing) if processing else {}
        for job in active:
            phase = job["phase"]
            ready = phase == "processing" and states.get(job.get("task")) == "completed"
            caption = ready or (phase == "publish" and job.get("record") and not job.get("original_caption"))
            if self.reload_pending and phase in ("processing", "publish", "stage"):
                # Let already generated captions reach the original during a long encode.
                # Keep polling an in-flight verifier without starting another check or switch.
                inspecting = (phase == "publish" and not job.get("verified_decode")
                              and (job.get("decode_progress") or {}).get("status") == "running")
                if not inspecting and not (caption and not job.get("cache_pending")):
                    continue
            if pause_links and phase == "stage":
                continue
            if phase == "held" or job.get("retry_at", 0) > now:
                continue
            if phase == "checking":
                if job["updated"] < self.started:
                    if self.services.postprocess().tasks_for_av(job["av"]):
                        trial.update(job, "held", message="推送前中断，请核对已有任务")
                    else:
                        row = next((r for r in self.services.subscriptions().get_subscribed_av()
                                    if r["id"] == job["av"]), None)
                        if row and row.get("download_status") == "queued" and not row.get("qb_hash"):
                            self.services.subscriptions().update_av_download(job["av"], dict(
                                download_status="skipped", download_message="推送前中断，等待订阅复查"))
                        trial.update(job, "skipped", message="推送前中断，等待订阅复查")
                continue
            if phase == "adding" and job["updated"] >= self.started and now - job["updated"] < 180:
                continue
            # Poll the Worker even while copying another verified file. Keep
            # confirmations, short download polls and metadata checks independent.
            lane = ("caption_cache" if caption and job.get("cache_pending")
                    else "caption_ack" if caption and (job.get("early_caption") or {}).get("published")
                    else "caption" if caption
                    else "switch" if phase == "publish" and job.get("verified_decode")
                    else "publish" if phase == "publish"
                    else "confirm" if phase in ("commit","indexing","settling","confirmed")
                    else "link" if phase in ("linking","stage") else "dispatch" if phase == "processing"
                    else "metadata" if phase == "metadata"
                    else "poll")
            lanes.setdefault(lane, []).append(job)
        for lane, candidates in lanes.items():
            # A paused playback, slow scraper or offline device must not block other titles.
            last = self.turns.get(lane, 0)
            ordered = sorted(candidates, key=lambda j: (j["created"] <= last, j["created"]))
            for job in ordered:
                if self.run(lane, self.advance, job, run_id=job["run"]):
                    self.turns[lane] = job["created"]
                    break
