"""Playback history, independent of the subscription and upgrade state machines."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import time
from uuid import uuid4

from .catalog import canonical_av_id
from .playback_versions import finished, ownership
from .media_clients import ITEM, Refused, check
from .media_recycle import inside, save_json, stamp
from .scanner import VIDEO_EXTS, in_recycle_dir


def key_for(path):
    return hashlib.sha256(str(path).encode()).hexdigest()[:32]


def read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def policy(data):
    config = read(data / "library-policy.json")
    return config.get("generation", "") if config.get("enabled") is True else ""


def set_policy(data, enabled):
    if bool(policy(data)) != enabled:
        save_json(data / "library-policy.json", {"enabled": enabled, "generation": uuid4().hex})


def source_stamp(path):
    info = stamp(path)
    return [info[k] for k in ("size", "mtime", "device", "inode")]


class MediaLinks:
    """Only an observed path and Jellyfin ID can generate a deletion notice."""

    def __init__(self, data):
        self.file = data / "library-links.json"
        self.generation = policy(data)
        self.rows = read(self.file)
        self.before = {k:dict(v) for k,v in self.rows.items()}

    def save(self):
        if self.before != self.rows or not self.file.exists():
            save_json(self.file, self.rows)

    def import_legacy(self, jobs, subs):
        if self.file.exists():
            return
        old = read(self.file.parent / "library-observed.json")
        refs = [(s["jellyfin_path"], s["id"], s["jellyfin_item_id"], s["qb_hash"]) for s in subs
                if s.get("jellyfin_path") and s.get("jellyfin_item_id") and s.get("qb_hash")]
        for path, items in finished(jobs).items():
            if len(items) == 1 and items[0][1] is not None:
                job = items[0][0]
                refs.append((path, job["av"], job["record"]["item"], job["hash"]))
        for path, av, item, digest in refs:
            key = key_for(path)
            previous = old.get(key, [])
            if previous[:2] == [item, digest]:
                self.rows[key] = dict(path=path, av=av, ids=[item], hash=digest, binding="历史订阅",
                                      original=previous[2] if len(previous) == 3 else "", reason="升级前记录，需手动核对")

    def observe(self, cards, jobs, subs, tasks, torrents, roots, client, resolved, recycle):
        self.import_legacy(jobs, subs)
        removed, sources = set(), defaultdict(list)
        for record in recycle.entries():
            if record["state"] == "restored":
                continue
            if record["mode"] != "source":
                removed.add(record["path"])
            elif record["state"] != "purged":
                sources[record["path"]].append(record)
        subscriptions, outputs, direct, links = (defaultdict(list) for _ in range(4))
        for sub in subs:
            subscriptions[sub.get("jellyfin_path")].append(sub)
        for task in tasks:
            if task.get("status") == "completed" and task.get("output_path") and task.get("input_path"):
                outputs[task["output_path"]].append(task)
        need_links = any(c.get("nlink", 1) > 1 and c["ids"] for c in cards.values())
        for digest, torrent in torrents.items():
            if not torrent.get("content_path"):
                continue
            p = Path(torrent["content_path"])
            direct[str(p)].append(digest)
            if need_links and p.suffix.lower() in VIDEO_EXTS and inside(p, roots) and not in_recycle_dir(p):
                try:
                    s = p.lstat()
                    if s.st_nlink > 1 and s.st_ino:
                        links[s.st_dev, s.st_ino].append((digest, str(p)))
                except OSError:
                    continue
        uses = Counter(i for c in cards.values() for i in c["ids"])
        by_code = Counter(canonical_av_id(c["av"]) for c in cards.values() if c["ids"] and c["av"])
        for name, card in cards.items():
            ids = sorted(set(card["ids"]))
            if not ids or not all(ITEM.fullmatch(i) for i in ids):
                continue
            target = Path(name)
            av = card["av"]
            playback = resolved.get(name)
            if playback and (playback.problem or playback.stage == "switching"):
                # Do not carry an old deletion timer across a switch or ambiguous ownership.
                self.rows[card["key"]] = dict(path=name, ids=ids, av=av, hash="", original="",
                    binding="标准库", reason=playback.problem or "正在确认新版", blocked=True)
                continue
            candidates = {}
            source_missing = False
            problem = (card.get("metadata") or {}).get("conflict", "")
            if playback and playback.previous:
                retired = {entry.job["task"] for entry in playback.previous}
                outputs[name] = [task for task in outputs[name] if task.get("id") not in retired]
            if card.get("nlink", 1) > 1:
                s = target.stat()
                for digest, raw in links[s.st_dev, s.st_ino]:
                    if name != raw and target.samefile(raw):
                        candidates[digest, raw] = "硬链接"
            for task in outputs[name]:
                if task.get("av_id"):
                    raw = task["input_path"]
                    digest = task.get("torrent_hash")
                    if not digest and len(direct[raw]) == 1:
                        digest = direct[raw][0]
                    if av and canonical_av_id(av) != canonical_av_id(task["av_id"]):
                        problem = "转码任务与播放编号不符"
                    elif digest:
                        av = task["av_id"]
                        candidates[digest, raw] = "已完成转码" if task.get("torrent_hash") else "历史输入路径"
            if playback and playback.current:
                job, src = playback.current.job, playback.current.source
                record = job["record"]
                if record["item"] not in ids:
                    problem = "入库条目已变化"
                try:
                    ownership(src, record["identity"], record.get("sha256"))
                except FileNotFoundError:
                    source_missing = True
                except (Refused, OSError, KeyError):
                    problem = "标准库文件与入库回执不符"
                candidates[job["hash"], str(src)] = "标准库回执"
            for sub in subscriptions[name]:
                if (sub.get("jellyfin_item_id") and sub["jellyfin_item_id"] not in ids
                        or av and canonical_av_id(av) != canonical_av_id(sub["id"])):
                    problem = "原订阅与当前条目不符"
                av = av or sub["id"]
                digest = sub.get("qb_hash")
                if digest and candidates and any(h != digest for h, _ in candidates):
                    problem = "订阅与原种不符"
                if not candidates and digest and sub.get("jellyfin_item_id") in ids:
                    raw = (torrents.get(digest) or {}).get("content_path")
                    if raw and name != raw:
                        candidates[digest, raw] = "订阅记录"
            row = dict(path=name, ids=ids, av=av, hash="", original="", binding="仅播放记录")
            if playback:
                row["version_ref"] = playback.reference
            # Keep the old input visible for diagnosis. A historical path is not authority
            # to recycle whatever happens to occupy it today.
            history = {t["input_path"] for t in outputs[name] if t["input_path"] != name}
            if len(history) == 1:
                previous = Path(next(iter(history)))
                if inside(previous, roots) and not in_recycle_dir(previous):
                    row.update(history=str(previous), binding="历史转码记录")
            if direct[name]:
                row.update(binding="直接做种")
            try:
                check(len(ids) == 1 and uses[ids[0]] == 1, "多路径或共用 Jellyfin 条目")
                check(len(candidates) <= 1 and len(subscriptions[name]) <= 1,
                      "多个历史关联，请手动核对")
                check(not direct[name], "播放文件同时用于做种，没有独立原片")
                check(not problem, problem)
                check(candidates, "缺少可核实的独立原片")
                (digest, raw), label = next(iter(candidates.items()))
                src = Path(raw)
                if source_missing:
                    if (not playback.stage and digest not in torrents and not direct[raw]
                            and not client.shared_items.intersection(ids) and card["nlink"] == 1
                            and all(t["input_path"] == raw for t in outputs[name])
                            and recycle.holds_source(sources.get(name, ()), playback, client)):
                        card["source_recycled"] = True
                        raise Refused("原片和种子已移入回收站")
                    raise Refused("标准库文件与入库回执不符")
                check(raw != name and inside(src, roots) and not in_recycle_dir(src)
                      and src.suffix.lower() in VIDEO_EXTS and direct[raw] == [digest], "原片或 qB 路径已变化")
                identity = source_stamp(src)
                check(identity[0] > 0 and card["size"] > 0, "文件为空")
                row.update(hash=digest, original=raw, binding=label, identity=identity)
                check(label not in {"历史输入路径", "订阅记录"}, "仅有历史记录，需人工确认")
                check(av and by_code[canonical_av_id(av)] <= 1, "多个播放版本或缺少编号")
                check(not cards.get(raw, {}).get("ids"), "原片也在播放库中")
                check(card.get("nlink", 1) == (2 if target.samefile(src) else 1), "存在其他硬链接")
                check(not client.shared_items.intersection(ids), "共用 Jellyfin 条目")
                check(not any(t["input_path"] != raw for t in outputs[name]),
                      "存在其他历史输入记录")
                check(client.catalog_scope, "无法核实当前媒体库")
                if self.generation and not (playback and (playback.previous or playback.stage)):
                    row.update(armed=self.generation, scope=client.catalog_scope)
            except (Refused, OSError) as exc:
                row["reason"] = str(exc) if isinstance(exc, Refused) else "原片不可访问"
                row["blocked"] = bool(problem or source_missing or len(candidates) > 1 or len(ids) != 1)
            self.rows[card["key"]] = row
            card.update(av=av, binding=row["binding"], original=row["original"], history=row.get("history", ""),
                        reason=row.get("reason", ""))
            if row.get("blocked"):
                card["blocked"] = True
            if row["hash"]:
                card["hash"] = row["hash"]
        return removed

    def missing(self, client, playback, known, cards, poll):
        active_ids = {i for card in cards.values() for i in card["ids"]}
        active_codes = {canonical_av_id(c["av"]) for c in cards.values() if c["av"]}
        owners = Counter(r["original"] for r in self.rows.values() if r.get("original"))
        pending = []
        uid = None
        now = time.time()
        for key, row in self.rows.items():
            p = Path(row["path"])
            if (str(p) in known or str(p) in cards or not inside(p, playback) or in_recycle_dir(p)
                    or not p.parent.parent.is_dir() or p.is_symlink() or p.exists()
                    or not row["ids"] or active_ids.intersection(row["ids"]) or str(p) in client.catalog_paths):
                row.pop("since", None)
                continue
            uid = uid or client.user()
            if not all(client.missing(uid, i) for i in row["ids"]):
                row.pop("since", None)
                continue
            reason = row.get("reason", "")
            if not reason and (not self.generation or row.get("armed") != self.generation):
                reason = "未开启自动回收或早于本次启用"
            if not reason and (row.get("scope") != client.catalog_scope or not client.covers(p)):
                reason = "媒体库范围或连接已变化"
            if not reason and (owners[row["original"]] != 1 or canonical_av_id(row["av"]) in active_codes
                               or row["original"] in cards or row["original"] in client.catalog_paths):
                reason = "原片共用或存在其他版本"
            if not reason and poll:
                if now - row.get("since", now) > 1200:
                    row.pop("since", None)
                row.setdefault("since", now)
            if reason and self.generation:
                row.pop("armed", None)
            eligible = not reason and poll and now - row.get("since", now) >= 300
            pending.append(dict(row, key=key, pending=True, eligible=eligible,
                                reason=reason or "等待下一轮核实，至少间隔 5 分钟"))
        if sum(bool(c.get("armed")) for c in pending) > 1:
            for c in pending:
                if c.get("armed"):
                    self.rows[c["key"]].pop("armed", None)
                    c.update(eligible=False, reason="多条记录同时缺失，请手动核对")
        return pending
