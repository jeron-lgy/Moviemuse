"""A distinct task and seed for each future upgrade. Never invoke the legacy recycling path."""
from __future__ import annotations

import os
import time

from . import resident, trial, upgrades, release_policy
from .release import archive_source
from .standard_runner import LibraryJob, playback, seed_receipt
from ..postprocessing import standard, upgrade_files
from ..postprocessing.standard import require


class UpgradeJob(LibraryJob):
    def parent(self):
        base = self.job["upgrade"]
        parent = resident.read(base["run"])
        require(parent["phase"] == "done" and parent["av"] == self.av and parent["run"] != self.job["run"]
                and (parent.get("watch_id") or base.get("manual"))
                and parent.get("watch_id") == self.job.get("watch_id")
                and parent["hash"] == base["hash"] != self.digest and parent["record"]["item"] == base["item"],
                "旧版托管任务不匹配")
        return parent

    def owned(self):
        base = self.job["upgrade"]
        task = self.post.get_task(self.task)
        qb = self.post.get_qb_torrent(self.digest) or {}
        row = self.row()
        require(resident.read(self.job["run"])["revision"] == self.job["revision"]
                and task and task["task_type"] == "standard_upgrade" and task["av_id"] == self.av
                and task["torrent_hash"] == self.digest and task["source_version_id"] == base["version"]
                and task["data"].get("upgrade") == base and not task["supersede_version_id"]
                and qb.get("task_id") == self.task and qb["av_id"] == self.av
                and qb["category"] == "moviemuse-new" and trial.standard_tags_match(qb.get("tags"), self.job)
                and row.get("jellyfin_item_id") == base["item"]
                and (row.get("qb_hash", "") == base["hash"]
                     or (self.job["phase"] == "confirmed" and row.get("qb_hash") == self.digest)),
                "任务与订阅或 qB 绑定不符")
        return task

    def confirm(self):
        row = self.torrent()
        if not row:
            if time.time() - self.job["started"] > 180:
                self.step("held", "未找到洗版下载，不重复提交")
            return
        task = self.post.get_task(self.task)
        binding = self.post.get_qb_torrent(self.digest)
        base = self.job["upgrade"]
        detached = (base.get("manual") or {}).get("candidate_only")
        original = base["hash"] if detached else self.parent()["hash"]
        require(task and task["task_type"] == "standard_upgrade" and task["av_id"] == self.av
                and task["status"] in ("mteam_searching","torrent_pushed") and task["torrent_hash"] in ("",self.digest)
                and task["data"]["release_profile"]["torrent_hash"] == self.digest
                and task["data"]["upgrade"] == base and original == self.row().get("qb_hash", "")
                and (not binding or binding["task_id"] == self.task), "拒绝重绑旧任务")
        if not binding or not task["torrent_hash"]:
            self.post.bind_qb_torrent(task_id=self.task,av_id=self.av,torrent_hash=self.digest,
                category=row["category"],tags=row["tags"],save_path=row["save_path"])
        self.step("downloading","已核对洗版种子，旧版可播")

    def compare(self, task, record):
        values = upgrades.policy_for(self.job)
        parent = self.parent()
        manual = self.job["upgrade"].get("manual")
        version = upgrades.parent_binding(self.post, self.row(), parent, manual=manual)
        require(version["id"] == self.job["upgrade"]["version"], "活动版本归属异常")
        previous = version["metadata"]["release_profile"]
        candidate = archive_source(task["data"]["release_profile"],record,self.job["source"],self.job["size"])
        if manual:
            from .manual_wash import check_offer
            require(not manual["candidate_only"] and candidate["torrent_id"] == manual["selected"],
                    "本次候选未获替换授权")
            ok, reason = check_offer(previous, candidate, values, manual["mode"], False)
        else:
            ok, reason = release_policy.verdict(previous,candidate,values)
        require(ok,"当前策略不允许替换")
        return release_policy.classify(candidate,values), reason

    def tick(self):
        job = self.job
        phase = job["phase"]
        if phase in ("adding","confirming"):
            return self.confirm()
        task = self.owned()
        if phase == "downloading":
            require(task["status"] in ("torrent_pushed","downloading"), "下载任务状态变化")
            return trial.poll(job,self.services,task,self.torrent_client,self.config)
        slot,product = standard.paths(job)
        if (job["upgrade"].get("manual") or {}).get("candidate_only"):
            # A historical, unowned movie never enters staging, encoding or playback replacement.
            require(phase == "stage" and task["status"] in {"downloading", "archived"}, "独立候选状态异常")
            seed_receipt(self.torrent_client, self.config, job, slot)
            self.post.update_qb_torrent(self.digest, status="downloaded", completed_at=time.time())
            if task["status"] != "archived":
                require(self.post.update_task(self.task, expected_status="downloading", status="archived",
                        data={"candidate_only": True, "candidate_file": job["source"]}), "任务变化，未登记候选")
                self.event("candidate_saved", "候选已独立下载，未替换或改动原影片")
            self.step("skipped", "候选已独立下载，原版和做种保持不变", candidate_saved=True)
            return
        if phase == "processing":
            if task["status"] != "completed":
                return self.worker(slot,product,task)
            require(not task["error_code"] and not task["data"].get("subtitle_failure"), "字幕未验收")
            return self.step("publish","新版字幕已生成，随对应视频切换，旧版可播",
                             original_caption={"deferred":True})
        if phase == "publish" and not job.get("verified_decode"):
            return self.verify_decode(task,product)
        parent = self.parent()
        self.verify(slot)
        seed_receipt(self.torrent_client,self.config,parent,standard.paths(parent)[0])
        with playback(self.config,job,slot) as gate:
            if phase == "stage":
                record = upgrade_files.plan(slot,job,parent)
                _,reason = self.compare(task,record)
                require(not os.path.lexists(product.parent), "已存在计算目录，拒绝复用")
                self.post.update_qb_torrent(self.digest,status="downloaded",completed_at=time.time())
                if task["status"] == "downloading":
                    require(self.post.update_task(self.task,expected_status="downloading",input_path=str(slot.source),
                            output_path=str(product),needs_subtitle=True,status="waiting_worker",
                            data={"instant_play":record}), "任务变化，未派发")
                else:
                    require(task["status"] == "waiting_worker" and task["data"]["instant_play"]["run"] == job["run"],
                            "非本次文件交接")
                self.step("processing","洗版源核对通过 · "+reason,record=record)
                return
            if phase == "publish":
                return self.prepare(slot,product,task,parent,gate)
            if phase in ("commit","indexing","settling","confirmed"):
                return self.finish(slot,product,task,parent,gate)
            raise ValueError("未知洗版阶段")

    def prepare(self,slot,product,task,parent,gate):
        job = self.job
        record = standard.refresh(slot,job["record"],full=True)
        profile, reason = self.compare(task, record)
        proof = job["verified_decode"]
        require(proof.get("status") == "verified" and all(proof.get(k) == v
                for k,v in self.decode_binding(task,product).items()), "算力端验收回执不匹配")
        digest,size,caption = standard.accepted(self.post,task,job,product,decode=proof)
        previous = gate.lookup(record["item"])
        require(previous and previous["codec"] == "av1" and previous["size"] == parent["product_size"]
                and previous["size"] != size and gate.subtitle_proof(previous,parent["change"]["subtitle_digest"]),
                "旧版条目或字幕无法核实")
        if not gate.idle(record["item"]):
            return self.step("publish","旧版正在播放，等待空闲切换",retry_at=time.time()+30)
        change = upgrade_files.prepare(slot,record,product,parent,digest,caption)
        self.step("commit","已记录洗版回退路径，等待空闲",before=previous,record=record,change=change,
                  product_size=size,verified_profile=profile,reason=reason)

    def finish(self,slot,product,task,parent,gate):
        job = self.job
        record = standard.refresh(slot,job["record"])
        change = job["change"]
        item_id = record["item"]

        def idle(*, allow_missing=False):
            self.verify(slot)
            seed_receipt(self.torrent_client,self.config,parent,standard.paths(parent)[0])
            return bool((gate.lookup(item_id) or allow_missing) and gate.idle(item_id))

        if job["phase"] == "commit":
            self.compare(task,record)
            def authorized():
                self.compare(task,record)
                return idle()
            result = upgrade_files.commit(slot,record,change,authorized)
            if result == "busy":
                return self.step("commit","等待播放空闲，保留旧版",retry_at=time.time()+30)
            if result == "restored":
                gate.notify(item_id)
                return self.step("held","洗版切换未完成，已恢复旧版")
            self.step("indexing","等待 Jellyfin 识别新版和字幕",record=record,switch_at=time.time(),notified=False)
        if job["phase"] == "indexing" and not job.get("notified"):
            gate.notify(item_id)
            self.step("indexing",job["message"],notified=True,retry_at=time.time()+5)
            return
        item = gate.lookup(item_id)
        proof = gate.subtitle_proof(item,change["subtitle_digest"]) if item and item["codec"] == "av1" else None
        if not proof or item["size"] != job["product_size"]:
            if job["phase"] == "indexing" and time.time()-job["switch_at"] > 300:
                result = upgrade_files.commit(slot,record,change,lambda:idle(allow_missing=True),rollback=True)
                if result == "restored":
                    self.step("held","新版识别超时，已恢复旧版与旧字幕")
                    gate.notify(item_id)
                    self.event("upgrade_rollback","已恢复旧版与旧字幕")
            return
        if job["phase"] == "indexing":
            upgrade_files.commit(slot,record,change,idle,confirm=True)
            self.step("settling","新版已可播放，登记版本",final_caption=dict(proof,at=time.time()),record=record)
        if job["phase"] == "settling":
            if job["record"] != record:
                upgrade_files.commit(slot,record,change,idle,confirm=True)
            meta = dict(worker_output=str(product), release_profile=dict(job["verified_profile"],generated_zh=True),
                        verified_decode=job["verified_decode"])
            require(self.post.confirm_standard_upgrade(task_id=self.task,previous_id=job["upgrade"]["version"],
                version_id=task["data"]["version_id"],path=str(slot.target),
                retained=upgrade_files.retained(slot,change),metadata=meta), "活动版本归属异常")
            self.step("confirmed","新版已登记，正在核对订阅")
        active = self.post.active_version(self.av)
        require(active and active["id"] == task["data"]["version_id"] and active["path"] == str(slot.target),
                "活动版本归属异常")
        profile = active["metadata"]["release_profile"]
        require(self.sub.update_av_download(self.av,dict(status="in_library",library_status="in_library",
                library_checked_at=time.time(),library_confirmed_at=time.time(),library_confirmation_source="jellyfin",
                jellyfin_item_id=item_id,jellyfin_path=str(slot.target),qb_hash=self.digest,
                mteam_torrent_id=profile["torrent_id"],mteam_torrent_title=profile["title"],download_status="completed",
                downloaded_at=job["started"],download_message="已确认新版 AV1 和字幕，保留新旧做种源")), "订阅已变化")
        preserved = all(job["before"][k] == item[k] for k in ("position","favorite","played"))
        self.event("upgrade_confirmed","洗版确认，原始做种和旧播放版本已保留",item=item_id,preserved=preserved)
        self.step("done","洗版完成，保留旧版和做种文件")
