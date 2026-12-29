"""Explicit, expiring previews for the development standard library. All writes require a separate decision."""
from __future__ import annotations

from collections import Counter
import re
import threading
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException

from ..postprocessing.standard import require
from ..playback_versions import PlaybackVersions
from . import copy_maintenance as copies, history_links, resident, subscription_review as review, trial

TTL = 30 * 60
_cached = (0, {})


def _signature(row):
    return tuple(row.get(k) for k in ("status", "library_status", "library_checked_at", "library_confirmed_at",
                                      "jellyfin_item_id", "jellyfin_path",
                                      "qb_hash", "download_status", "download_message",
                                      "library_confirmation_source", "wash"))


def current_finding(row):
    expires, table = _cached
    result = table.get(row["id"])
    if not result or result[0] != _signature(row):
        return None
    if expires > time.time():
        return result[1]
    if result[1].get("tier"):
        return dict(result[1], previous=True)
    return None


def _public(row):
    return {key:value for key, value in row.items() if not key.startswith("_")}


def _error(exc):
    # Never display network responses, credentials, SQL or file paths.
    if isinstance(exc, httpx.HTTPError):
        return "服务未响应或拒绝连接，请核对 Jellyfin、qB 和算力端"
    if isinstance(exc, ValueError) and re.fullmatch(r"[\u4e00-\u9fff qBJellyfinWorkerAV1，、。]{3,58}", str(exc)):
        return str(exc)
    if isinstance(exc, OSError):
        return "文件或存储暂不可用"
    return "无法确认全部凭据，保留原状"


def summary(records, work):
    return dict(subscriptions=len(records), history=dict(Counter(r["action"] for r in records)),
                tiers=dict(Counter(r["tier"] for r in records if r.get("tier"))),
                copies=len(work), copy_actions=dict(Counter(c["action"] for c in work)),
                bytes=sum(c["bytes"] for c in work), due_bytes=sum(c["bytes"] for c in work if c["action"] == "cleanup"),
                backlog=sum(bool(c.get("backlog")) for c in work),
                paused_due=sum(c["action"] == "paused" and c.get("due", False) for c in work),
                recheck=sum(bool(c.get("recheck")) for c in work),
                recheck_bytes=sum(c["bytes"] for c in work if c.get("recheck")),
                **{k:sum(c.get(k, 0) for c in work) for k in ("parts", "part_bytes", "captions", "caption_bytes")})


class Maintenance:
    def __init__(self, queue):
        self.queue = queue
        self.services = queue.services
        self.copies = copies.Copies(queue.services, queue.client, queue.compute)
        self.lock = threading.RLock()
        self.plan = None
        self.progress = dict(state="idle")
        self.next_auto = 0
        self.deferred = {}

    def register(self, app):
        path = "/api/subscriptions/standard/maintenance"
        app.add_api_route(path, self.status, methods=["GET"])
        app.add_api_route(path + "/preview", self.preview, methods=["POST"])
        app.add_api_route(path + "/preview-history", self.preview_history, methods=["POST"])
        app.add_api_route(path + "/confirm", self.confirm, methods=["POST"])

    def _ready(self):
        if not resident.enabled() or self.queue.draining or self.queue.reload_pending:
            raise HTTPException(409, "标准库不可用或正在更新")
        if self.progress["state"] == "running":
            raise HTTPException(409, "已有核对在进行，请稍后再试")

    def status(self):
        if not resident.enabled():
            raise HTTPException(404, "未运行标准库")
        with self.lock:
            settings = copies.policy()
            data = dict(self.progress, policy={k:v for k,v in settings.items() if k != "included"})
            if self.plan and self.plan["expires"] > time.time():
                plan = self.plan
                data["preview"] = dict(token=plan["token"], created=plan["created"], expires=plan["expires"],
                    history_only=plan["history_only"],
                    summary=plan["summary"], subscriptions=[_public(r) for r in plan["subscriptions"]],
                    copies=[_public(r) for r in plan["copies"]])
            return data

    def _start(self, operation, fn, total):
        def wrapped():
            try:
                payload = fn()
                with self.lock:
                    self.progress.update(state="done", **payload)
            except Exception as exc:
                with self.lock:
                    self.progress.update(state="error", message=_error(exc), error_type=type(exc).__name__)
        old = self.progress
        self.progress = dict(state="running", operation=operation, finished=0, total=total, started=time.time())
        if not self.queue.run("maintenance", wrapped):
            self.progress = old
            raise HTTPException(409, "维护通道忙，请稍后重新试算")
        return dict(state="running", operation=operation)

    def _advance(self):
        with self.lock:
            self.progress["finished"] += 1

    def preview(self):
        return self._begin_preview(False)

    def preview_history(self):
        return self._begin_preview(True)

    def _begin_preview(self, history_only):
        with self.lock:
            self._ready()
            self.plan = None
            return self._start("preview", lambda: self._preview(history_only), 0)

    def _preview(self, history_only):
        global _cached
        settings = copies.policy()
        rows, managed, waiting = review.groups(self.services)
        history = [row for av, row in rows.items() if av not in managed | waiting]
        journals = [] if history_only else resident.jobs()
        jobs = [j for j in journals if j["phase"] == "done" and j.get("hash")]
        retired = {}
        if any(j.get("upgrade") for j in jobs):
            post = self.services.postprocess()
            versions = PlaybackVersions(post, journals, post.list_tasks(limit=None))
            for name, entries in versions.ready.items():
                if len(entries) > 1:
                    row = rows.get(entries[0][0]["av"])
                    current = versions.resolve(name, [], [row] if row else [])
                    retired.update((e.job["run"], e) for e in current.previous)
        with self.lock:
            self.progress.update(total=len(history) + len(jobs), stage="历史订阅与媒体库比对")
        records = review.inspect_history(self.services, history, self._advance)
        for av in rows:
            if av in managed:
                records.append(dict(id=av, scope="standard", action="managed", reason="标准库任务，单独核对工作副本"))
            elif av in waiting:
                records.append(dict(id=av, scope="standard", action="waiting", reason="等待资源，保持原订阅"))
        records.sort(key=lambda r:r["id"])
        items = []
        try:
            inventory = copies.worker_inventory(self.queue.compute) if jobs else None
        except Exception:
            inventory = None
        for job in jobs:
            with self.lock:
                self.progress.update(current=job["av"], stage="核对做种、AV1、字幕与副本凭据")
            try:
                if job["run"] in retired:
                    item = copies.historical_copy(retired[job["run"]])
                else:
                    require(inventory, "算力端离线或回执不完整")
                    item = self.copies.inspect(job, rows.get(job["av"]), settings, inventory)
            except Exception as exc:
                item = dict(id=job["av"], run=job["run"], action="review", reason=_error(exc), bytes=0)
            items.append(item)
            self._advance()
        now = time.time()
        require(settings == copies.policy(), "策略变化，请重新试算")
        with self.lock:
            self.plan = dict(token=uuid4().hex, created=now, expires=now + TTL, settings=settings, history_only=history_only,
                             subscriptions=records, copies=items, summary=summary(records, items))
            # Cache labels only. Candidate paths, selections and authority expire with the preview.
            _cached = (now + TTL, {r["id"]:(_signature(rows[r["id"]]), {
                                  k:r[k] for k in ("tier", "code", "action", "jellyfin", "exact", "matches",
                                                   "reason", "qb", "playback_verified", "audit_code", "processing", "needs_transcode", "needs_subtitle") if k in r})
                                  for r in records if r["scope"] == "history"})
        return dict(message="只读试算完成，未改写记录或文件")

    def _record(self, selected):
        from .history_audit import persist
        global _cached
        rows, managed, waiting = review.groups(self.services)
        subset = [rows[r["id"]] for r in selected if r["id"] in rows and r["id"] not in managed | waiting]
        fresh = review.inspect_history(self.services, subset, self._advance)
        results = persist(self.services.postprocess(), selected, fresh)
        _cached = (0, {})
        count = sum(r["ok"] for r in results)
        return dict(results=results, message=f"已保存 {count} 条核对结果，{len(results)-count} 条变更未覆盖")

    def confirm(self, payload: dict):
        with self.lock:
            self._ready()
            plan = self.plan
            action = payload.get("action")
            if (not plan or plan["expires"] <= time.time() or payload.get("token") != plan["token"]
                    or payload.get("confirmed") is not True or plan["settings"] != copies.policy()):
                raise HTTPException(409, "缺少有效试算或确认，请重新试算")
            if not isinstance(action, str):
                raise HTTPException(400, "操作无效")
            if action == "record":
                selected = [r for r in plan["subscriptions"] if r.get("_audit")]
                if not selected or payload.get("ids") != [r["id"] for r in selected]:
                    raise HTTPException(409, "核对范围已变化，请重新试算")
                result = self._start(action, lambda: self._record(selected), len(selected))
                self.plan = None
                return result
            history = action in history_links.ACTIONS or action == "repair"
            if plan["history_only"] and not history:
                raise HTTPException(409, "历史订阅试算不包含工作副本操作")
            if action == "policy":
                requested = payload.get("include", [])
                eligible = {c["run"]:c for c in plan["copies"] if c["action"] in ("archive", "retain")}
                if (not isinstance(requested, list)
                        or any(not isinstance(k, str) or k not in eligible for k in requested)
                        or len(set(requested)) != len(requested)):
                    raise HTTPException(409, "历史副本超出试算范围")
                try:
                    updated = copies.configure(plan["settings"], payload.get("hours"), payload.get("automatic"),
                                               [eligible[k] for k in requested])
                except ValueError as exc:
                    raise HTTPException(409, "策略不合法或已变更") from exc
                self.plan = None
                self.next_auto = 0
                self.progress = dict(state="done", operation=action, message="已保存工作副本保留策略")
                return dict(state="done", policy={k:v for k,v in updated.items() if k != "included"})
            if not history and action not in ("archive", "cleanup"):
                raise HTTPException(400, "操作无效")
            ids = payload.get("ids")
            group, key = ("subscriptions", "id") if history else ("copies", "run")
            available = {r[key]:r for r in plan[group] if r["action"] == action
                         or (action == "archive" and r.get("can_archive"))}
            if (not isinstance(ids, list) or not ids or len(ids) > len(available)
                    or any(not isinstance(k, str) or k not in available for k in ids) or len(set(ids)) != len(ids)):
                raise HTTPException(409, "只能确认此次试算列出的同类条目")
            selected = [dict(available[k]) for k in ids]
            if history:
                self._selection(payload, action, selected)
            continue_from = plan if action == "choose" and plan["history_only"] else None
            self.plan = None
            try:
                return self._start(action, lambda: self._execute(action, selected, plan["settings"],
                                                                 continue_from), len(ids))
            except HTTPException:
                self.plan = plan
                raise

    @staticmethod
    def _selection(payload, action, selected):
        if action in ("repair", "align"):
            if set(payload) - {"action", "confirmed", "token", "ids"}:
                raise HTTPException(409, "状态修复不能携带播放版本")
            return
        choices = payload.get("targets")
        if (not isinstance(choices, dict) or set(choices) != {r["id"] for r in selected}
                or set(payload) - {"action", "confirmed", "token", "ids", "targets"}):
            raise HTTPException(409, "每部影片都需要选择一个播放版本")
        items, paths = set(), set()
        for row in selected:
            choice = choices[row["id"]]
            if (not isinstance(choice, str) or choice not in row.get("_targets", {})
                    or row.get("tier") != history_links.ACTIONS[action]
                    or (action != "choose" and choice != row.get("target"))
                    or not any(o["key"] == choice and not o["blocked"] for o in row["options"])):
                raise HTTPException(409, "所选版本不在该记录的可用候选中")
            target = row["_targets"][choice]
            if target["item"] in items or target["path"] in paths:
                raise HTTPException(409, "多部影片指向同一播放条目，请重新核对")
            items.add(target["item"])
            paths.add(target["path"])
            row["_choice"] = choice

    def _repair(self, candidate, row, item):
        av = candidate["id"]
        action = candidate["action"]
        require(item and item["action"] == action and item["_proof"] == candidate["_proof"], "试算后记录已变更")
        def backup(before, after):
            resident.write(copies.storage() / "history" / (uuid4().hex + ".json"),
                           dict(id=av, at=time.time(), action=action, before=before, after=after))
        with trial.LOCK:
            require(not any(j["av"] == av and (j.get("hash") or j["phase"] not in resident.TERMINAL)
                            for j in resident.jobs()) and not any(t.get("av_id") for t in
                            self.services.postprocess().tasks_for_av(av)), "发现关联任务")
            sub = self.services.subscriptions()
            if action in ("repair", "align"):
                saved = sub.repair_history(row, item["_patch"], backup, status_only=action == "align")
            else:
                proof = item["_targets"][candidate["_choice"]]
                saved = sub.save_history_choice(row, action, proof, backup)
            require(saved, "订阅或文件归属已变化，不覆盖")

    def _continue_choices(self, plan, results):
        # Consume the old token. Keep the original expiry and the untouched proofs.
        # Each subsequent selection still needs its own confirmation and fresh checks.
        if plan["expires"] <= time.time():
            return
        outcomes = {r["id"]:r["ok"] for r in results}
        records = []
        for row in plan["subscriptions"]:
            av = row["id"]
            if av not in outcomes:
                records.append(row)
            elif outcomes[av]:
                records.append(dict(id=av, scope="history", action="keep", manual=True,
                                    reason="已手选播放条目，保留原下载记录"))
            else:
                # Do not offer failed candidates again under the old evidence.
                records.append(dict(row, action="review", options=[], _targets={},
                                    reason="上次未能确认，保留原记录，请重新试算"))
        if any(row.get("tier") == "E" for row in records):
            with self.lock:
                self.plan = dict(plan, token=uuid4().hex, subscriptions=records, summary=summary(records, []))

    def _execute(self, action, selected, settings, continue_from=None):
        results = []
        history = action in history_links.ACTIONS or action == "repair"
        if history:
            with self.lock:
                self.progress.update(stage="重新核对所选记录与播放来源")
            rows, managed, waiting = review.groups(self.services)
            subset = [rows[r["id"]] for r in selected if r["id"] in rows and r["id"] not in managed | waiting]
            fresh = {r["id"]:r for r in review.inspect_history(self.services, subset)}
        for entry in selected:
            with self.lock:
                self.progress.update(current=entry["id"], stage="复核订阅" if history else "复核文件与内容摘要")
            try:
                if history:
                    self._repair(entry, rows.get(entry["id"]), fresh.get(entry["id"]))
                else:
                    self.copies.apply(entry, settings, action)
                results.append(dict(id=entry["id"], ok=True, message="已完成"))
            except Exception as exc:
                results.append(dict(id=entry["id"], ok=False, message=_error(exc)))
            self._advance()
        count = sum(r["ok"] for r in results)
        if continue_from and count:
            self._continue_choices(continue_from, results)
        return dict(results=results, message=f"完成 {count} 条，需复核 {len(results) - count} 条")

    def tick(self, now, active):
        """Independent, low-frequency, idle-only lane. A never-armed installation does no external I/O."""
        if (now < self.next_auto or self.queue.reload_pending or self.queue.draining
                or any(j["phase"] not in ("held", "downloading", "metadata") for j in active)):
            return
        self.next_auto = now + 300
        settings = copies.policy()
        if not settings["automatic"]:
            return
        with self.lock:
            if self.progress["state"] == "running" or (self.plan and not self.plan["history_only"]
                                                       and self.plan["expires"] > now):
                return
            self.queue.run("maintenance", self._automatic, settings, now)

    def _automatic(self, settings, now):
        # At most one work copy per idle pass. Fail closed on unavailable services.
        status = None
        rows = {r["id"]:r for r in self.services.subscriptions().get_subscribed_av()}
        for job in resident.jobs():
            if job["phase"] != "done" or not job.get("hash") or self.deferred.get(job["run"], 0) > now:
                continue
            row = rows.get(job["av"]) or {}
            confirmed = row.get("library_confirmed_at") or 0
            if row.get("qb_hash") != job["hash"] or (not copies.automatic_for(settings, confirmed)
                    and job["run"] not in settings.get("included", {})):
                continue
            journal = copies.journal_for(job)
            expiry = copies.deadline(settings["hours"], confirmed)
            # The historical opt-in grants eventual retirement only. It must not start a
            # library-wide handoff or re-read existing media as soon as the policy is saved.
            if job["run"] in settings.get("included", {}) and (expiry is None or expiry > now):
                continue
            if journal and (journal["phase"] == "released" or expiry is None or expiry > now):
                continue
            try:
                if status is None:
                    status = self.queue.compute.status()
                    if status.get("compute_enabled") is not True or status.get("online") is not True:
                        return
                if not copies.automatic_allowed(status, expiry):
                    continue
                inventory = copies.worker_inventory(self.queue.compute, status)
                item = self.copies.inspect(job, row, settings, inventory, preparing=True)
                require(item["automatic"], "授权后文件身份变化，等待重新核对")
                if item["action"] in {"archive", "cleanup"} and not self.queue.reload_pending:
                    self.copies.apply(item, settings, item["action"], automatic=True)
                self.next_auto = time.time() + 30
            except Exception as exc:
                self.deferred[job["run"]] = time.time() + 1800
                self.services.log("warning", "subscription", "工作副本保留，稍后复查",
                                  {"av_id":job["av"], "reason":_error(exc)})
            break
