"""Retention of completed standard-library transcodes. No download or playback writes."""
from __future__ import annotations

import json
import math
import re
import time
from uuid import uuid4

from ...shared.compute_protocol import VERSION
from ..path_mapping import rewrite_backend_path_to_console
from ..postprocessing import standard, work_copy
from ..postprocessing.standard import require
from ..worker_binding import matches_node, matches_receipt
from . import resident, trial
from .standard_runner import playback, seed_receipt
from .subscription_review import fingerprint

HOURS = (0, 24, 168, -1)


def storage():
    return resident.root() / "maintenance"


def policy():
    path = storage() / "policy.json"
    if not path.exists():
        return dict(hours=24, automatic=False, since=0, revision="")
    data = json.loads(path.read_bytes())
    require(type(data["hours"]) is int and data["hours"] in HOURS and type(data["automatic"]) is bool
            and type(data["since"]) in (float, int) and math.isfinite(data["since"])
            and (not data["automatic"] or data["since"] > 0)
            and re.fullmatch("[0-9a-f]{32}", data["revision"]), "工作副本策略异常")
    included = data.get("included", {})
    require(isinstance(included, dict) and all(re.fullmatch(r"mm(?:std|dev)-[a-f0-9]{16}", run)
            and re.fullmatch("[a-f0-9]{64}", value) for run, value in included.items()), "历史副本授权异常")
    return data


def configure(before, hours, automatic, include=None):
    require(resident.enabled() and policy() == before and type(hours) is int and hours in HOURS
            and type(automatic) is bool, "策略已变更，请重新试算")
    same_period = before["automatic"] and automatic and hours == before["hours"]
    since = (before["since"] if same_period else time.time()) if automatic else 0
    included = dict(before.get("included", {})) if same_period else {}
    for item in include or []:
        require(automatic and hours == before["hours"] and hours in (24, 168)
                and item["action"] in ("archive", "retain") and item["expires"] > time.time()
                and not item["automatic"], "仅可明确加入本次试算通过且尚未到期的副本")
        included[item["run"]] = _authorization(item["_evidence"])
    data = dict(hours=hours, automatic=automatic, since=since, revision=uuid4().hex, included=included)
    resident.write(storage() / "policy.json", data)
    return data


def _authorization(evidence):
    stamps = dict(evidence["stamps"])
    journal = evidence["journal"]
    if journal.get("phase") in ("releasing", "staged", "released"):
        stamps["work"] = journal["work"]
    return fingerprint([evidence["binding"], evidence["revision"], evidence["version"], stamps])


def automatic_for(settings, confirmed, evidence=None):
    if not settings["automatic"] or not settings["since"] > 0:
        return False
    if confirmed > settings["since"]:
        return True
    if evidence is None:
        return False
    expected = settings.get("included", {}).get(evidence["binding"]["run"])
    return bool(expected and expected == _authorization(evidence))


def deadline(hours, confirmed):
    return None if hours == -1 else confirmed + hours * 3600


def _journal_file(job):
    return storage() / "handoffs" / resident.path(job["run"]).name


def journal_for(job):
    path = _journal_file(job)
    if not path.exists():
        return {}
    journal = json.loads(path.read_bytes())
    require(journal["task"] == job["task"] and journal["run"] == job["run"]
            and journal["digest"] == job["change"]["digest"]
            and journal["phase"] in {"archived", "releasing", "staged", "released"},
            "工作副本台账不符")
    return journal


def runtime(status):
    enabled = status.get("compute_enabled")
    require(status.get("online") is True and status.get("worker_id") and type(enabled) is bool
            and (not enabled or "library_handoff" in status.get("capabilities", [])),
            "原算力端离线或暂停状态无法确认")
    return (status["worker_id"], enabled, status.get("runtime_changed_at"), status.get("maintenance_resumed_at"))


def automatic_allowed(status, expires):
    # Older nodes can't tell whether a deadline passed while they were paused.
    _, enabled, changed, resumed = runtime(status)
    return (enabled and type(changed) in (float, int) and math.isfinite(changed) and changed > 0
            and type(resumed) in (float, int) and math.isfinite(resumed) and 0 <= resumed <= changed
            and (expires is None or expires > resumed))


def worker_inventory(compute, status=None):
    status = status if status is not None else compute.status()
    runtime(status)
    inventory = compute.get("/api/transcode/jobs?limit=0")
    storage_status = inventory.get("storage") or {}
    jobs = {x["id"]:x for x in inventory["jobs"]}
    require(status["worker_id"] == inventory["worker_id"] and len(jobs) == inventory["total"]
            and storage_status.get("history_complete") is True and not storage_status.get("write_failed"),
            "Worker 历史回执不完整")
    return status, jobs


def excluded_files(job):
    """Informational only. Never follow a link, recurse, or include these files in retirement."""
    _, product = standard.paths(job)
    counts = dict(parts=0, part_bytes=0, captions=0, caption_bytes=0)
    if not product.parent.is_dir() or product.parent.resolve() != product.parent:
        return counts
    for p in product.parent.iterdir():
        if p.is_symlink() or not p.is_file():
            continue
        if p.suffix == ".part":
            counts["parts"] += 1
            counts["part_bytes"] += p.lstat().st_size
        elif p.suffix in (".srt", ".vtt"):
            counts["captions"] += 1
            counts["caption_bytes"] += p.lstat().st_size
    return counts


def historical_copy(edition):
    """Display only. No proof, handoff, opt-in or cleanup action for a superseded release."""
    job, path = edition.job, edition.work
    phase = journal_for(job).get("phase")
    require(phase in {None, "archived", "released"}, "旧版交接中断，请核对原任务")
    require(not path.is_symlink() and path.resolve() == path, "旧版工作副本位置已变化")
    size = 0
    if path.exists():
        info = path.lstat()
        require(phase != "released" and path.is_file() and info.st_size == job["product_size"]
                and info.st_nlink == 1, "旧版工作副本状态已变化")
        size = info.st_size
    action = "released" if phase == "released" else "superseded"
    message = "旧版工作副本已清理" if phase == "released" else (
        "洗版前的工作副本，保留原文件" if size else "旧版没有在用的工作副本")
    return dict(id=job["av"], run=job["run"], action=action, reason=message,
                bytes=size, archived=phase == "archived", **excluded_files(job))


def _local(services, job, row):
    av = job["av"]
    require(resident.enabled() and job["standard"] and job["resident"] and job["phase"] == "done"
            and resident.read(job["run"]) == job and not any(j["av"] == av for j in resident.active()),
            "任务仍在变化或存在关联任务")
    post = services.postprocess()
    task = post.get_task(job["task"])
    qb = post.get_qb_torrent(job["hash"])
    require(task and qb and task["status"] == "completed" and not task.get("error_code")
            and task["id"] == qb["task_id"] == job["task"] and task["av_id"] == qb["av_id"] == av
            and task["task_type"] == ("standard_upgrade" if job.get("upgrade") else "subscription")
            and row and task["torrent_hash"] == row.get("qb_hash") == job["hash"]
            and qb["category"] == "moviemuse-new" and trial.standard_tags_match(qb["tags"], job),
            "原任务、订阅与做种绑定不符")
    slot, product = standard.paths(job)
    data = task["data"]
    done = data["worker_done"]
    attempt = data["worker_job_id"]
    versions, _ = post.library_lineage([av])
    active = [v for v in versions if v["status"] == "active"]
    require(len(active) == 1 and active[0]["id"] == data["version_id"] and active[0]["path"] == str(slot.target)
            and active[0]["file_size"] == job["product_size"], "活动版本不唯一或已变化")
    meta = active[0]["metadata"]
    digest = job["change"]["digest"]
    require(data.get("instant_play", {}).get("run") == job["run"]
            and meta["task_id"] == done["task_id"] == task["id"]
            and done["status"] == "worker_done" and data["worker_id"] == job["worker"]
            and done["job_id"] == attempt and re.fullmatch("[0-9a-f]{32}", attempt)
            and done["target_codec"] == "av1" and matches_receipt(task, done)
            and data["transcode_validation"].get("ok") and not data.get("subtitle_failure")
            and data["transcode_validation"]["codec_name"] == "av1"
            and task["input_path"] == str(slot.source)
            and task["output_path"] == meta["worker_output"] == str(product)
            and rewrite_backend_path_to_console(done["output_path"]) == str(product)
            and digest == done["output_sha256"] == meta["output_sha256"]
            and re.fullmatch("[0-9a-f]{64}", digest), "转码、字幕验收或副本凭据不符")
    confirmed = row.get("library_confirmed_at")
    require(row["id"] == av and row["jellyfin_item_id"] == job["record"]["item"]
            and row["jellyfin_path"] == str(slot.target) and row["library_status"] == "in_library"
            and row["download_status"] == "completed" and row["library_confirmation_source"] == "jellyfin"
            and type(confirmed) in (float, int) and 0 < job["created"] <= confirmed <= time.time()
            and confirmed >= job.get("switch_at", 0), "缺少有效的 Jellyfin 入库确认")
    return task, dict(run=job["run"], worker_id=job["worker"], task_id=job["task"], job_id=attempt,
                      confirmed_at=confirmed, item_id=row["jellyfin_item_id"], output_sha256=digest,
                      size=job["product_size"])


def _worker(compute, inventory, task, binding, journal):
    status, jobs = inventory
    current = jobs.get(binding["job_id"]) or {}
    recheck = bool(current.get("publication_recheck") is True and current.get("status") == "failed"
                   and current.get("error_code") == "worker_output_unconfirmed")
    path = current.get("output_path")
    require(matches_node(task, compute, status) and matches_receipt(task, current)
            and (recheck or current.get("status") == "worker_done")
            and current.get("task_id") == binding["task_id"] and current.get("av_id") == task["av_id"]
            and current.get("output_sha256") == binding["output_sha256"]
            and current.get("publication_size") == binding["size"]
            and current.get("target_codec") == "av1" and path == task["data"]["worker_done"]["output_path"],
            "缺少同一设备和任务的成功回执")
    require(not any(other.get("status") not in ("worker_done", "failed", "cancelled")
                    and path in (other.get("input_path"), other.get("output_path"), other.get("temporary_path"))
                    for other in jobs.values()), "副本正在被算力端使用")
    receipt = current.get("library_receipt") or {}
    phase = receipt.get("phase", "")
    if receipt:
        require(receipt == dict(binding, phase=phase), "算力端已有不同交接凭证")
    allowed = {"": ("", "archived"), "archived": ("archived",), "releasing": ("archived", "releasing"),
               "staged": ("releasing", "released"), "released": ("released",)}
    require(phase in allowed[journal.get("phase", "")], "交接阶段不一致")
    return phase, recheck


def _external(services, torrent_client, job):
    config = trial.check_settings(services, job)
    slot, _ = standard.paths(job)
    seed_receipt(torrent_client, config, job, slot)
    with playback(config, job, slot) as gate:
        item = gate.lookup(job["record"]["item"])
        require(item and item["codec"] == "av1" and item["size"] == job["product_size"]
                and gate.subtitle_proof(item, job["change"]["subtitle_digest"]), "Jellyfin 播放版或中文字幕未确认")


class Copies:
    def __init__(self, services, client, compute):
        self.services, self.client, self.compute = services, client, compute
        self._verified = {}

    def row(self, av):
        return next((r for r in self.services.subscriptions().get_subscribed_av() if r["id"] == av), {})

    def inspect(self, job, row, settings, inventory, *, applying=False, preparing=False):
        task, binding = _local(self.services, job, row)
        journal = journal_for(job)
        phase, recheck = _worker(self.compute, inventory, task, binding, journal)
        confirmed = binding["confirmed_at"]
        expires = deadline(settings["hours"], confirmed)
        released = journal.get("phase") == "released"
        resume = journal.get("phase") in ("releasing", "staged")
        due = not released and expires is not None and expires <= time.time()
        status = inventory[0]
        state = runtime(status)
        if not state[1] and not released:
            return dict(id=job["av"], run=job["run"], action="paused", automatic=False,
                        can_archive=False, due=due, expires=expires, confirmed=confirmed, recheck=recheck,
                        bytes=binding["size"] if journal.get("phase") != "staged" else 0,
                        reason="交接中断，暂停保留" if resume else "到期，暂停保留" if due else "算力端暂停，保留副本")
        deep = not released and not preparing and (recheck or resume or due or applying)
        stamps = work_copy.check_files(job, journal, deep=False)
        # Preview clicks may reuse a recent comparison only for the exact same files (including
        # ctime). Every approved operation reads the bytes again, regardless of this memory cache.
        if deep:
            now = time.monotonic()
            proof = fingerprint([binding, stamps, journal])
            previous, valid_until = self._verified.get(job["run"], ("", 0))
            if applying or proof != previous or now > valid_until:
                require(work_copy.check_files(job, journal, deep=True) == stamps, "读取期间文件变化")
                if not applying:
                    self._verified = {k:v for k, v in self._verified.items() if v[1] > now}
                    self._verified[job["run"]] = (proof, now + 1800)
        _external(self.services, self.client, job)
        require(stamps == work_copy.check_files(job, journal, deep=False), "核对时文件发生变化")
        archived = journal.get("phase") == "archived"
        action = ("released" if released else "cleanup" if due else "review" if resume else
                  "archive" if not archived else "retain")
        backlog = due and not automatic_allowed(status, expires)
        reason = ("工作副本已清理" if released else "上次清理中断，等待重新确认" if resume else
                  "已到期，须手动确认清理" if backlog else
                  "副本已到期，原片与播放版保留" if due else "回执待核对，文件摘要一致" if recheck else
                  "已交接，按策略保留" if archived else "已确认入库，待交接")
        evidence = dict(binding=binding, stamps=stamps, journal=journal, phase=phase, runtime=state,
                        version=task["data"]["version_id"], revision=job["revision"], recheck=recheck)
        return dict(id=job["av"], run=job["run"], bytes=binding["size"] if stamps["work"] else 0,
                    confirmed=confirmed, expires=expires, due=due, recheck=recheck, archived=archived,
                    verified=deep, action=action, can_archive=not journal, reason=reason,
                    backlog=backlog, automatic=automatic_allowed(status, expires) and automatic_for(settings, confirmed, evidence),
                    _proof=fingerprint(evidence), _evidence=evidence, **excluded_files(job))

    def _post(self, binding, phase):
        payload = dict(binding, protocol_version=VERSION, phase=phase)
        response = self.compute.post("/api/transcode/jobs/" + binding["job_id"] + "/library-handoff",
                                     payload, timeout=20)
        require(response.get("worker_id") == binding["worker_id"] and response.get("protocol_version") == VERSION
                and response.get("receipt") == dict(binding, phase=phase), "算力端未确认交接")

    def apply(self, candidate, settings, action, *, automatic=False):
        def allowed(item):
            return ((action == "archive" and item.get("can_archive") and item["action"] in ("archive", "cleanup"))
                    or (action == "cleanup" and item["action"] == "cleanup"))
        require(allowed(candidate), "不在本次试算范围")
        job = resident.read(candidate["run"])
        row = self.row(job["av"])
        current = self.inspect(job, row, settings, worker_inventory(self.compute), applying=True)
        require(allowed(current) and current["_proof"] == candidate["_proof"]
                and current["verified"] and (not automatic or current["automatic"]),
                "试算后文件、任务或授权范围变化")
        evidence = current["_evidence"]
        binding, stamps, phase = evidence["binding"], evidence["stamps"], evidence["phase"]
        journal = dict(evidence["journal"])
        def checkpoint(value):
            journal.update(phase=value, updated=time.time())
            resident.write(_journal_file(job), journal)
        def check_runtime():
            require(runtime(self.compute.status()) == evidence["runtime"] and evidence["runtime"][1],
                    "算力端暂停或状态变化，请重新试算")
        def guard():
            require(policy() == settings, "保留策略已变更")
            _, same = _local(self.services, job, self.row(job["av"]))
            require(same == binding, "任务已变更")
            snapshot = work_copy.check_files(job, journal, deep=False)
            require(all(snapshot[k] == v for k, v in stamps.items() if k != "work"), "播放版或源文件变化")
            if journal.get("phase") not in {"releasing", "staged"}:
                require(stamps["work"] == snapshot["work"], "工作副本已发生变化")
            check_runtime()
        with trial.LOCK:
            guard()
            if not phase:
                self._post(binding, "archived")
                phase = "archived"
            if not journal:
                journal.update(run=job["run"], task=job["task"], digest=binding["output_sha256"],
                               confirmed_at=binding["confirmed_at"], job_id=binding["job_id"])
                checkpoint("archived")
            if action == "archive":
                return
            require(current["due"] and settings["hours"] != -1, "副本尚未到期")
            if journal["phase"] == "archived":
                journal.update(nonce=uuid4().hex, work=stamps["work"], folder=stamps["folder"])
                checkpoint("releasing")
            if phase == "archived":
                check_runtime()
                self._post(binding, "releasing")
                phase = "releasing"
            if phase == "releasing":
                work_copy.retire(job, journal, checkpoint, guard)
                check_runtime()
                self._post(binding, "released")
            checkpoint("released")
