"""Resume only the qB part of a confirmed recycle restore, including after restart."""
from __future__ import annotations

from contextlib import closing
import os
import threading
import time

import httpx

from .media_clients import Refused, check
from .media_recycle import check_links, fingerprint, same, stamp

RUNNING = {"pending", "checking", "waiting"}
CHECKING = {"checkingDL", "checkingUP"}
STOPPED = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP"}


def progress(row):
    status = row.get("verification")
    if not status:
        return None
    return dict(phase=status["phase"], message=status["message"], attempt=status["attempt"],
                running=status["phase"] in RUNNING, retry=status["phase"] in {"failed", "review"}
                and not status.get("external"))


def retry(recycle, row):
    check(row["state"] == "verifying", "请选择已还原、尚未核实的种子")
    status = row["verification"]
    if status["phase"] in RUNNING:
        return
    check(progress(row)["retry"], "请先在 qB 核对种子归属")
    now = time.time()
    # After confirmed piece damage the user may repair bytes in place. Only the
    # same file can be offered for a fresh check, without moving or starting it.
    repaired = status.get("repaired")
    if status.get("incomplete"):
        (path, info), = [(src, info) for src, _, info in recycle.files(row)
                         if str(src) == row["seed"]["content_path"] and info["role"] == "做种原片"]
        current = stamp(path)
        check(all(current[k] == info[k] for k in ("device", "inode", "size")) and current["inode"],
              "原片已被替换，请在 qB 核对")
        repaired = dict(current, fingerprint=fingerprint(path))
    # Discard the previous attempt's timeout, never its binding to the added torrent.
    row["verification"] = dict(phase="pending", message="正在重新核对种子", started=now, next=now,
        attempt=status["attempt"] + 1, added=status.get("added", False), added_on=status.get("added_on"),
        intent=status.get("intent", status["started"]), repaired=repaired)
    recycle.save(row, "verifying")


def _source(row, recycle):
    seed = row["seed"]
    pairs = list(recycle.files(row))
    check_links(pairs, restored=True)
    original, = [(src, info) for src, _, info in pairs
                 if info["role"] == "做种原片" and str(src) == seed["content_path"]]
    same(original[0], row["verification"].get("repaired") or original[1])
    return original[1]["size"]


def _attributes(seed, item):
    def tags(row):
        return {tag.strip() for tag in (row.get("tags") or "").split(",") if tag.strip()}
    return ((seed.get("category") or "") == (item.get("category") or "") and tags(seed) == tags(item))


def _inspect(client, recycle, row, busy):
    """One short inspection. A POST response never counts as a completed verification."""
    status, seed = row["verification"], row["seed"]
    now = time.time()
    check(not status.get("external"), "请在 qB 核对原任务")
    raw = (recycle.dir / (row["key"] + ".torrent")).read_bytes()
    client.check_seed(seed, raw)
    item = client.restored_torrent(seed)
    if not item:
        if now - status["started"] > 180:
            return "review", "未找到原任务，已保留种子备份，请核对 qB"
        return "waiting", "文件已还原，等待 qB 确认种子"
    added_on = item.get("added_on")
    if status.get("added_on") and added_on != status["added_on"]:
        status["external"] = True
        return "review", "qB 任务已被替换，请在下载器核对"
    if added_on:
        status["added_on"] = added_on
    state = item["state"]
    if state == "checkingResumeData":
        # Reading fastresume data is not a completed piece check, even if it ends in stoppedDL.
        return "pending", "正在读取种子续传信息"
    if state in CHECKING:
        status["observed"] = True
        return "checking", "文件已还原，qB 正在校验已有数据"
    if state not in STOPPED:
        return "review", "qB 任务未停止或状态异常，请在下载器核对"
    size = _source(row, recycle)
    file = client.restored_files(seed, size)
    check(item.get("size", size) == size, "原片和种子大小不一致")
    if not status.get("added"):
        # An interrupted POST can only be attributed to this restore if qB also
        # reports its creation in this request's time window.
        check(added_on and abs(added_on - status.get("intent", status["started"])) <= 60,
              "添加回执未确认，无法核实任务创建时间，请在 qB 核对")
        status["added"] = True
    if not _attributes(seed, item):
        return "review", "原分类或标签不一致，请在 qB 核对后刷新"
    if state in {"stoppedUP", "pausedUP"} and item.get("progress") == 1 and item.get("amount_left") == 0:
        proof = client.restored_pieces(seed)
        count = proof.get("pieces_num")
        if (item.get("completed") != size or file.get("progress", 1) != 1
                or proof.get("total_size", size) != size
                or (count is not None or "pieces_have" in proof)
                and (type(count) is not int or count <= 0 or count != proof.get("pieces_have"))):
            return "review", "完成字节或分片数量不一致，已保留备份"
        # qB answers info, files and piece queries separately. A user can take over
        # or replace the task while those replies are in flight.
        _source(row, recycle)
        latest = client.restored_torrent(seed)
        if not latest or latest.get("added_on") != added_on or not _attributes(seed, latest):
            return "review", "qB 任务归属已变化，已保留备份，请核对"
        if any(latest.get(k) != item.get(k) for k in ("state", "size", "completed", "progress", "amount_left")):
            return "review", "校验期间 qB 任务状态已变化，已保留备份，请核对"
        return "verified", "种子已校验 100%，保持停止"
    if status.get("observed") or (status.get("requested") and
                                   0 < item.get("completed", 0) < size and
                                   item["completed"] != status.get("before_check")):
        status["incomplete"] = True
        return "failed", "已有数据未通过分片校验，请检查原片后重新校验"
    if status.get("requested"):
        if now - status["requested"] >= 180:
            return "failed", "未能确认校验结果，请核对 qB 后重试"
        return "checking", "已请求校验，等待 qB 返回结果"
    if busy:
        status["started"] = now
        return "pending", "文件已还原，等待上一颗种子校验完成"
    status["before_check"] = item.get("completed")
    # This is a decision, not yet a command. The caller must persist it first.
    return "request", "已请求校验，等待 qB 返回结果"


class RecoveryQueue:
    """A single controller worker. Cache only outstanding journals, never scan on an idle tick."""

    def __init__(self, library):
        self.library = library
        self.pending = None
        self.worker = threading.Lock()

    def note(self, row):
        # Called by Recycle.save while the library lock is held.
        if self.pending is not None:
            if row["state"] == "verifying":
                self.pending[row["key"]] = dict(row, verification=dict(row["verification"]))
            else:
                self.pending.pop(row["key"], None)

    def records(self):
        if self.pending is None:
            self.pending = {r["key"]: r for r in self.library.recycle().entries() if r["state"] == "verifying"}
        return self.pending.values()

    def run(self, stop, queue):
        while not stop.wait(3):
            if queue and (queue.draining or queue.reload_pending):
                continue
            try:
                self.tick()
            except Exception as exc:
                self.library.services.log("warning", "library", "种子恢复进度暂时无法读取",
                                          {"error": type(exc).__name__})

    def tick(self):
        if (os.getenv("MOVIEMUSE_ACCEPTANCE") == "1" or os.getenv("MOVIEMUSE_SAFE_MODE") == "1"
                or not self.worker.acquire(blocking=False)):
            return
        try:
            with self.library.lock:
                active = [r for r in self.records() if r["verification"]["phase"] in RUNNING]
                if not active:
                    return
                first = min(active, key=lambda r: r["verification"]["next"])
                if first["verification"]["next"] > time.time():
                    return
                recycle = self.library.recycle()
                row = recycle.read(first["key"])
                if row["state"] != "verifying" or row["verification"] != first["verification"]:
                    self.note(row)
                    return
                busy = any(r is not first and (r["verification"].get("requested")
                           or r["verification"].get("observed")) for r in active)
            self._poll(recycle, row, busy)
        finally:
            self.worker.release()

    def _poll(self, recycle, row, busy):
        status = row["verification"]
        try:
            # No subscription/library lock held across reads, disk checks or qB requests.
            with closing(self.library.client()) as client:
                phase, message = _inspect(client, recycle, row, busy)
                if phase == "request":
                    latest = client.restored_torrent(row["seed"])
                    if (not latest or latest.get("state") not in STOPPED or
                            latest.get("completed") != status["before_check"]):
                        phase, message = "pending", "qB 状态已变化，正在重新核对"
                    else:
                        check(latest.get("added_on") == status.get("added_on") and _attributes(row["seed"], latest),
                              "qB 任务归属已变化，请重新核对")
                        status.update(phase="checking", message=message, requested=time.time())
                        with self.library.lock:
                            recycle.save(row, "verifying")
                        client.recheck(row["seed"])
                        phase = "checking"
                status.pop("failures", None)
        except httpx.HTTPError:
            count = status["failures"] = status.get("failures", 0) + 1
            phase, message = "waiting", "文件已还原，等待 qB 恢复连接"
            if count >= 30:
                phase, message = "review", "长时间无法连接 qB，请检查连接后重试"
        except Refused as exc:
            phase, message = "review", str(exc)
        except (OSError, TypeError, AttributeError, KeyError, ValueError):
            phase, message = "review", "文件、备份或校验记录异常，请先核对"
        now = time.time()
        if phase in RUNNING and now - status["started"] >= 24 * 3600:
            phase, message = "review", "校验超时，未能确认结果，请核对 qB"
        status.update(phase=phase, message=message, next=now + min(60, 4 * 2**min(4, status.get("failures", 0))))
        with self.library.lock:
            if phase == "verified":
                recycle.save(row, "restored")
                recycle.finish(row)
                self.library.loaded = 0
            else:
                recycle.save(row, "verifying")
