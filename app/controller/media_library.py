"""Cover catalog, Jellyfin removal inbox and reviewed batch actions."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse, Response

from ..shared.runtime import settings
from .catalog import canonical_av_id
from .media_cleanup import Inventory
from .playback_versions import PlaybackVersions
from .postprocessing.playback_metadata import MetadataConflict, observe
from .media_clients import MediaClients, Refused, check
from .media_recycle import Recycle, RETENTION, inside
from .scan import exclusions, playback_dirs
from .scan_state import scan_cache
from .scanner import VIDEO_EXTS, detect_catalog_number, find_cover, in_recycle_dir
from .media_links import MediaLinks, key_for, policy, set_policy
from .duplicate_evidence import identity as file_identity
from .library_organization import Organization, build_groups, check_version, duplicate_guard, validate_survivors
from .library_subtitles import plan_subtitles
from . import library_advice, library_roles, seed_recovery
from .subscriptions import release_policy, resident, trial
from .subscriptions.acquisition import subscription_download_lock


def error(exc):
    if isinstance(exc, Refused):
        return str(exc)
    if isinstance(exc, httpx.HTTPError):
        return "无法核实 Jellyfin 或 qB 响应，请检查连接及权限"
    if isinstance(exc, OSError):
        return "文件不可访问或不支持同卷回收，请检查目录及权限"
    return "记录不完整或已变化，请重新核对"


def card_for(path, av=""):
    return dict(key=key_for(path), path=str(path), name=path.stem, av=av or detect_catalog_number(path.stem).upper(),
                ids=[], date="", watched=False, favorite=False, codec="", size=0, links=[], group="", scan=False)


def public(row):
    return dict(av=row["av"], path=row["path"], mode=row["mode"], hash=(row["seed"] or {}).get("hash"),
                automatic=row.get("automatic", False), previous_versions=row.get("previous_versions", []),
                verification=seed_recovery.progress(row),
                block=row["block"], unsubscribe=bool(row["subscription"]), missing=row["pending"],
                subtitles=[{k:op[k] for k in ("action","source","target")} for op in row.get("subtitles", [])],
                files=[{k:f[k] for k in ("path","role","size","links")} for f in row["files"]])


def duplicate_plan(inv, plan, group, card, survivors, preferred):
    rows = group["files"]
    if group.get("pairs"):
        check(library_roles.evidence(rows, inv.tasks, inv.torrents, inv.roots) == group["pairs"],
              "原片、转码记录或做种关系已变化，请重新同步")
    kept = {name for name, _ in survivors}
    candidates = [r for r in rows if r["path"] in kept]
    destination = next((r for r in candidates if r["key"] == preferred), None)
    if destination is None:
        if len(candidates) == 1:
            destination = candidates[0]
        else:
            playback = [r for r in candidates if r.get("playback_role") == "playback"]
            if len(playback) == 1:
                destination, = playback
    plan.update(preferred=preferred, subtitles=plan_subtitles(plan["files"], card, destination, inv))


class MediaLibrary:
    def __init__(self, services, connect=MediaClients):
        self.services = services
        self.connect = connect
        self.lock = threading.RLock()
        self.recoveries = seed_recovery.RecoveryQueue(self)
        self.cards = {}
        self.groups = {}
        self.tokens = {}
        self.loaded = 0
        self.last_scan = None
        self.notes = []
        self.coverage = {}

    def client(self):
        return self.connect(self.services.system_settings().get())

    def recycle(self):
        roots, trash, data = settings()
        return Recycle(data, trash, roots, self.services.subscriptions(), self.recoveries.note)

    def reconcile_restores(self):
        self.recoveries.tick()

    def recovery_status(self):
        with self.lock:
            return {r["key"]: seed_recovery.progress(r) for r in self.recoveries.records()}

    def automatic(self, payload: dict):
        enabled = payload.get("enabled")
        if payload.get("confirm") is not True or not isinstance(enabled, bool):
            raise HTTPException(400, "请明确确认自动回收设置")
        with self.lock:
            set_policy(settings()[2], enabled)
            Organization(settings()[2]).record("automatic", "开启" if enabled else "关闭")
            self.loaded = 0
        return dict(automatic=enabled)

    def poll(self):
        with self.lock, closing(self.client()) as client:
            self.collect(client, self.recycle(), poll=True)

    def auto_recycle(self, card, client, ledger, recycle):
        # Only called from the scheduler, never by a page load or manual sync.
        # Consume this observation before any external effect, even across a crash or restore.
        row = ledger.rows[card["key"]]
        row.pop("armed", None)
        row["reason"] = "已尝试自动回收，不再重试"
        ledger.save()
        try:
            with subscription_download_lock(card["av"]), trial.LOCK:
                check(os.getenv("MOVIEMUSE_ACCEPTANCE") != "1" and os.getenv("MOVIEMUSE_SAFE_MODE") != "1",
                      "安全模式下请手动核对")
                check(card.get("armed") and card["armed"] == policy(recycle.dir.parent), "自动回收已关闭")
                inv = Inventory(self.services, *settings()[:2], client, self.recoveries.records())
                plan = inv.plan(card, "all", False)
                check(not plan["previous_versions"], "洗版历史请手动预览清理范围")
                check(plan["seed"] and plan["seed"]["content_path"] == card["original"],
                      "做种原片已变化")
                check(not any(t.get("input_path") == card["original"] and t.get("output_path")
                              and t.get("output_path") != card["path"] and Path(t["output_path"]).exists()
                              for t in inv.tasks), "另有成品使用此原片")
                # Native deletion does not opt into cancelling subscriptions, removing
                # a work copy, sidecars, or creating a download block.
                sources = [f for f in plan["files"] if f["role"] == "做种原片"]
                check(len(sources) == 1 and sources[0]["links"] == 1, "仍有其他硬链接")
                plan.update(files=sources, subscription=None, automatic=True)
                check(not Path(card["path"]).exists() and card["armed"] == policy(recycle.dir.parent),
                      "播放文件已恢复或策略已变化")
                recycle.put(plan, client)
                return True
        except Exception as exc:
            # Never loop on a failed operation, including a prior rollback.
            card["reason"] = "请手动核对 · " + error(exc)
            row["reason"] = card["reason"]
            ledger.save()
            return False

    def collect(self, client, recycle, *, poll=False):
        roots, trash, data = settings()
        playback_roots = playback_dirs(roots, trash)
        jobs = resident.jobs()
        post = self.services.postprocess()
        tasks = post.list_tasks(limit=None)
        versions = PlaybackVersions(post, jobs, tasks)
        ready = versions.ready
        resolved = {}
        linked = defaultdict(list)
        for job in jobs:
            record = job.get("record") or {}
            if job["phase"] not in resident.TERMINAL and record.get("item") and record.get("path"):
                linked[record["path"]].append((job["av"], record["item"]))
        cards, notes = {}, []
        scan_cache.configure(data)
        scan = scan_cache.snapshot().result
        if scan:
            for f in scan.files:
                for path in [f.path, *map(Path, f.linked_paths)]:
                    if in_recycle_dir(path) or not inside(path, roots) or inside(path, exclusions(roots, trash)):
                        continue
                    cards[str(path)] = dict(card_for(path), size=f.size_bytes, group=f.group_key, scan=True,
                                            codec="")
        try:
            for item, source, name in client.catalog(playback_roots):
                path = Path(name)
                if (not inside(path, playback_roots) or in_recycle_dir(path) or inside(path, exclusions(roots, trash))
                        or path.suffix.lower() not in VIDEO_EXTS):
                    continue
                card = cards.setdefault(name, card_for(path))
                user = item.get("UserData") or {}
                streams = source.get("MediaStreams") or []
                video = next((s for s in streams if s.get("Type") == "Video"), {})
                width, height = video.get("Width") or 0, video.get("Height") or 0
                if height:
                    card.update(height=height, resolution="4K" if width >= 3800 or height >= 2100 else f"{height}p")
                chinese = [s for s in streams if s.get("Type") == "Subtitle" and str(s.get("Language")).lower() in
                           {"chi","zho","zh","chs","cht","zh-cn","zh-tw"}]
                if chinese:
                    card["subtitle"] = "中文字幕"
                    card["embedded_chinese"] = any(s.get("IsExternal") is False for s in chinese)
                ticks = source.get("RunTimeTicks") or item.get("RunTimeTicks")
                card.update(name=item.get("Name") or card["name"], date=item.get("DateCreated") or "",
                            ticks=ticks if isinstance(ticks, int) and ticks > 0 else 0,
                            playProgress=bool(user.get("PlaybackPositionTicks")) or card.get("playProgress", False),
                            watched=card["watched"] or bool(user.get("Played")),
                            favorite=card["favorite"] or bool(user.get("IsFavorite")),
                            size=source.get("Size") or card["size"],
                            codec=next((s.get("Codec","") for s in source.get("MediaStreams") or []
                                        if s.get("Type") == "Video"), ""))
                if item["Id"] not in card["ids"]:
                    if not card["ids"]:
                        card["poster_tag"] = (item.get("ImageTags") or {}).get("Primary", "")
                    card["ids"].append(item["Id"])
        except (httpx.HTTPError, Refused) as exc:
            notes.append(error(exc))
        qb_available = True
        try:
            torrents = client.torrents()
            seeds = {t["content_path"]:h for h,t in torrents.items() if t.get("content_path")}
        except (httpx.HTTPError, Refused) as exc:
            notes.append(error(exc))
            seeds, torrents = {}, {}
            qb_available = False
        # Jellyfin and the scan cache can both outlive a file. Derive identity and size
        # from the mounted file before it becomes selectable, including Jellyfin-only paths.
        aliases = defaultdict(list)
        subscriptions = recycle.subs.get_subscribed_av()
        subscribed = defaultdict(list)
        for sub in subscriptions:
            subscribed[sub.get("jellyfin_path")].append(sub)
        profiles = {t["id"]: (t.get("data") or {}).get("release_profile") for t in tasks if t.get("id")}
        for path, card in list(cards.items()):
            p = Path(path)
            try:
                if not p.is_file() or p.is_symlink() or p.resolve() != p.absolute():
                    del cards[path]
                    continue
                info = p.stat()
            except OSError:
                del cards[path]
                continue
            card["size"] = info.st_size
            card["stamp"] = str(file_identity(info))
            card["nlink"] = info.st_nlink
            card["subscribed"] = path in subscribed
            identity = (info.st_dev, info.st_ino) if info.st_nlink > 1 and info.st_ino else path
            aliases[identity].append(path)
            # Live playback numbers may exceed the scanner's format. Keep the display
            # binding separate from grouping, cleanup permissions and completed versions.
            if len(linked.get(path, ())) == 1:
                number, item_id = linked[path][0]
                if p.stem == number and card["ids"] == [item_id]:
                    card["playback_av"] = number
            if path in linked or path in ready:
                try:
                    card["metadata"] = observe(p, os.geteuid() if hasattr(os, "geteuid") else info.st_uid,
                                               summary=True, include_title=True)
                except MetadataConflict as exc:
                    card["metadata"] = {"conflict": str(exc)}
            if path in ready:
                playback = resolved[path] = versions.resolve(path, card["ids"], subscribed.get(path, []))
                card.update(standard=True, av=ready[path][0][0]["av"], version_ref=playback.reference)
                if playback.stage:
                    card.update(upgrade_state=playback.stage, upgrade_task=playback.task)
                if playback.problem:
                    card.update(blocked=True, reason=playback.problem)
                if not playback.current:
                    card["group"] = canonical_av_id(card["av"]) or path
                    continue
                job = playback.current.job
                if job.get("task"):
                    evidence = torrents if qb_available else None
                    card["current_version"] = playback.current.summary(evidence)
                    card["previous_versions"] = [entry.summary(evidence, old=True) for entry in playback.previous]
                source = job.get("verified_profile") or profiles.get(job.get("task")) or {}
                card["source_profile"] = {k: source[k] for k in ("edition","source_chinese","height","size_mb")
                                          if k in source}
                if job["hash"] in torrents:
                    card["hash"] = job["hash"]
            elif path in seeds:
                card["hash"] = seeds[path]
            card["group"] = canonical_av_id(card["av"]) or card["group"] or path
        for names in aliases.values():
            for path in names:
                cards[path].update(physical=names[0], links=[p for p in names if path != p])
        self.coverage = {}
        if not notes and client.catalog_scope:
            ledger = MediaLinks(data)
            removed = ledger.observe(cards, jobs, subscriptions, tasks, torrents, roots, client, resolved, recycle)
            for record in self.recoveries.records():
                name = record["path"]
                if name in cards:
                    cards[name]["recovering"] = True
                    ledger.rows.get(cards[name]["key"], {}).pop("armed", None)
            self.coverage = dict(observed=sum(bool(c["ids"]) for c in cards.values()),
                                 history=sum(bool(c.get("history") or c.get("previous_versions")) for c in cards.values()),
                                 linked=sum(bool(c.get("original")) for c in cards.values()),
                                 armed=sum(bool(ledger.rows.get(c["key"], {}).get("armed"))
                                           for c in cards.values() if c["ids"]))
            waiting = ledger.missing(client, playback_roots, removed, cards, poll)
            ledger.save()
            for record in waiting:
                card = card_for(Path(record["path"]), record["av"])
                card.update(record)
                if record["eligible"] and self.auto_recycle(card, client, ledger, recycle):
                    continue
                for internal in ("armed", "scope", "since", "eligible"):
                    card.pop(internal, None)
                cards[record["path"]] = card
        elif not notes:
            notes.append("未找到匹配的 Jellyfin 播放目录，已暂停删除核对")
        self.notes = notes
        self.groups = build_groups(cards, scan, tasks, seeds, data, torrents=torrents, roots=roots)
        self.cards = {c["key"]:c for c in cards.values()}
        self.last_scan = scan
        self.loaded = time.time()

    def listing(self, refresh: bool = False):
        with self.lock:
            recycle = self.recycle()
            if refresh or self.loaded < time.time() - 300 or scan_cache.snapshot().result is not self.last_scan:
                with closing(self.client()) as client:
                    self.collect(client, recycle)
            records = list(recycle.entries())
            trash = [dict(public(r), key=r["key"], state=r["state"], created=r["created"],
                          purge_at=r["created"]+RETENTION) for r in records
                     if r["state"] not in {"restored","purged"}]
            try:
                strategy = library_advice.strategy_summary(release_policy.load()["settings"])
            except (ValueError, OSError, KeyError, TypeError):
                strategy = None
            return dict(items=list(self.cards.values()), trash=sorted(trash,key=lambda r:-r["created"]),
                        strategy=strategy, resident=resident.enabled(),
                        **Organization(recycle.dir.parent).result(self.groups, records),
                        automatic=bool(policy(recycle.dir.parent)), coverage=self.coverage,
                        blocks=list(recycle.subs.download_exclusions().values()), notes=self.notes, at=self.loaded)

    def suggest(self, payload: dict):
        return self._suggest(payload.get("versions"))

    def _suggest(self, versions, completed=()):
        with self.lock:
            roots, trash, data = settings()
            try:
                return library_advice.suggest(self.groups, versions, Organization(data),
                                              playback_dirs(roots, trash), bool(self.notes), completed)
            except Refused as exc:
                raise HTTPException(409, str(exc)) from exc
            except (ValueError, OSError, KeyError, TypeError) as exc:
                raise HTTPException(409, "无法核实洗版策略或版本信息，请重新同步") from exc

    def organize(self, payload: dict):
        if payload.get("confirm") is not True:
            raise HTTPException(400, "请确认整理操作")
        with self.lock:
            try:
                count = Organization(settings()[2]).change(payload, self.groups, self.services.subscriptions())
            except (OSError, Refused, ValueError, TypeError, AttributeError) as exc:
                raise HTTPException(409, error(exc)) from exc
            return dict(ok=True, count=count)

    def cover(self, key: str):
        card = self.cards.get(key)
        headers = {"Cache-Control":"private, max-age=1800"}
        if card:
            if card["ids"]:
                try:
                    with closing(self.client()) as client:
                        result = client.poster(card["ids"][0])
                    if result:
                        return Response(result[0], media_type=result[1], headers=headers)
                except (httpx.HTTPError, Refused):
                    pass
            path = Path(card["path"])
            if path.resolve() == path and path.is_file():
                p = find_cover(path)
                if not p:
                    p = next((f for f in (path.with_suffix(".jpg"), path.parent / "poster.jpg",
                                          path.parent / "folder.jpg", path.parent / "cover.jpg") if f.is_file()), None)
                if p and p.resolve() == p and inside(p, settings()[0]) and p.suffix.lower() in (
                        ".jpg",".jpeg",".webp",".png"):
                    return FileResponse(p, headers=headers)
        raise HTTPException(404, "无封面")

    def preview(self, payload: dict):
        keys, mode = payload.get("keys"), payload.get("mode")
        if not isinstance(keys, list) or not keys or not all(isinstance(k,str) for k in keys):
            raise HTTPException(400, "请选择影片")
        plans, skipped, used, items = [], [], set(), []
        with self.lock, closing(self.client()) as client:
            chosen = set(keys)
            organization = Organization(settings()[2])
            versions = payload.get("versions") or {}
            if not isinstance(versions, dict):
                raise HTTPException(400, "无效的版本选择")
            suggested = payload.get("suggested") or []
            if not isinstance(suggested, list) or any(not isinstance(k, str) for k in suggested):
                raise HTTPException(400, "无效的建议清单")
            automatic = set(suggested) if mode == "duplicates" else set()
            fresh = self._suggest({k: versions.get(k) for k in automatic})["plans"] if automatic else {}
            try:
                inv = Inventory(self.services, *settings()[:2], client, self.recoveries.records())
            except Exception as exc:
                raise HTTPException(409, error(exc)) from exc
            for key in dict.fromkeys(keys):
                card = self.cards.get(key)
                try:
                    check(card, "选片已失效，请刷新")
                    group = self.groups[card["work"]]
                    check(not organization.remembered(group), "已在保留名单，请先解除")
                    if versions:
                        check(versions.get(group["key"]) == group["version"], "版本已变化，请重新同步")
                    survivors = []
                    if mode == "duplicates":
                        if group["key"] in automatic:
                            check(key in fresh[group["key"]]["drop"], "建议或字幕已变化，请重新整理")
                        survivors = duplicate_guard(group, card, chosen, versions, organization.remembered(group))
                    plan = inv.plan(card, "playback" if survivors else mode,
                                    not survivors and payload.get("block") is True, survivors=survivors)
                    if survivors:
                        duplicate_plan(inv, plan, group, card, survivors, fresh.get(group["key"], {}).get("best"))
                    paths = {f["path"] for f in plan["files"]}
                    paths.update(op["target"] for op in plan.get("subtitles", []) if op["action"] != "reuse")
                    check(not used.intersection(paths), "与已选版本共享文件，请分开核对")
                    item = public(plan)
                    if survivors:
                        kept = {name for name, _ in survivors}
                        identical = bool(card.get("sha256")) and any(
                            f["path"] in kept and f["size"] == card["size"] and f.get("sha256") == card["sha256"]
                            for f in group["files"])
                        reason = fresh.get(group["key"], {}).get("priority", {}).get(key)
                        item.update(identical=identical,
                                    selection_reason=reason or ("整文件校验一致" if identical else "手动标记"))
                    used.update(paths)
                    items.append(item)
                    plans.append((card, plan, survivors, group["key"] in automatic))
                except Exception as exc:
                    skipped.append(dict(path=(card or {}).get("path",key), reason=error(exc)))
            token = uuid4().hex
            self.tokens = {k:v for k,v in list(self.tokens.items())[-10:] if v[0]>time.time()}
            self.tokens[token] = (time.time()+600, plans)
            return dict(token=token, items=items, skipped=skipped)

    def commit(self, payload: dict):
        if payload.get("confirm") is not True:
            raise HTTPException(400, "请确认清单")
        with self.lock, closing(self.client()) as client:
            until, plans = self.tokens.pop(str(payload.get("token")), (0, []))
            if time.time() > until or not plans:
                raise HTTPException(409, "清单已失效，请重新预览")
            recycle = self.recycle()
            done, skipped = [], []
            organization = Organization(settings()[2])
            completed = set()
            for card, plan, survivors, automatic in plans:
                try:
                    with subscription_download_lock(card["av"]), trial.LOCK:
                        group = self.groups.get(card["work"])
                        check(group and group["version"] == card["version"] and not organization.remembered(group),
                              "保留设置或分组已变化，请重新预览")
                        validate_survivors(survivors)
                        inv = Inventory(self.services, *settings()[:2], client, self.recoveries.records())
                        current = inv.plan(card, plan["mode"], plan["block"], survivors=survivors)
                        if survivors:
                            duplicate_plan(inv, current, group, card, survivors, plan["preferred"])
                        check(current == plan, "清单已变化，请重新预览")
                        if automatic:
                            key = group["key"]
                            advice = self._suggest({key: card["version"]}, completed)["plans"][key]
                            check(card["key"] in advice["drop"] and advice["best"] == plan["preferred"],
                                  "建议或字幕已变化，请重新整理")
                        validate_survivors(survivors)
                        done.append(recycle.put(plan, client))
                        completed.add(card["key"])
                except Exception as exc:
                    skipped.append(dict(path=plan["path"], reason=error(exc)))
            self.loaded = 0
            return dict(done=done, skipped=skipped, warning=self.refresh(client) if done else "")

    @staticmethod
    def refresh(client):
        try:
            client.refresh()
        except Exception:
            return "请在 Jellyfin 中手动刷新媒体库"
        return ""

    def manage(self, payload: dict):
        op, key = payload.get("action"), str(payload.get("key",""))
        if payload.get("confirm") is not True:
            raise HTTPException(400, "请明确确认操作")
        with self.lock, closing(self.client()) as client:
            recycle = self.recycle()
            verification, refresh = None, False
            try:
                if op == "unblock":
                    origin = recycle.subs.download_exclusions()[key]["origin"]
                    check(origin == payload.get("origin"), "规则已变化")
                    recycle.subs.exclude_download(key, origin, remove=True)
                elif op == "block":
                    card = self.cards.get(key)
                    check(card and card["av"], "无法识别番号")
                    recycle.subs.exclude_download(card["av"], uuid4().hex)
                elif op == "dismiss":
                    card = self.cards.get(key)
                    check(card and card.get("pending"), "已处理")
                    ledger = MediaLinks(recycle.dir.parent)
                    ledger.rows.pop(key, None)
                    ledger.save()
                else:
                    row = recycle.read(key)
                    with subscription_download_lock(row["av"]), trial.LOCK:
                        if op == "restore":
                            refresh = row["state"] not in {"verifying", "restored"}
                            recycle.restore(row, client)
                            verification = seed_recovery.progress(row)
                        elif op == "recheck":
                            seed_recovery.retry(recycle, row)
                            verification = seed_recovery.progress(row)
                        elif op == "purge":
                            recycle.purge(row)
                        else:
                            raise Refused("未知操作")
            except Exception as exc:
                raise HTTPException(409, error(exc)) from exc
            if op in {"unblock","block","dismiss"}:
                Organization(recycle.dir.parent).record(op, key if op == "unblock" else card["av"] or card["path"])
            self.loaded = 0
            return dict(ok=True, warning=self.refresh(client) if refresh else "", verification=verification)

    def subtitle_paths(self, payload):
        keys = payload.get("keys")
        if (payload.get("confirm") is not True or not isinstance(keys, list) or not keys
                or not all(isinstance(k, str) for k in keys)):
            raise HTTPException(400, "请确认字幕文件清单")
        with self.lock:
            paths = []
            try:
                for k in dict.fromkeys(keys):
                    row = self.cards.get(k)
                    check(row and not row.get("pending"), "选择已失效，请重新同步")
                    check_version(row)
                    paths.append(row["path"])
            except (Refused, OSError) as exc:
                raise HTTPException(409, error(exc)) from exc
            return paths

    def register(self, app, queue, submit_paths=None):
        if submit_paths:
            @app.post("/api/library/subtitles")
            def library_subtitles(payload: dict):
                return submit_paths(self.subtitle_paths(payload))
        if queue:
            queue.check_deletions = self.poll
        app.get("/api/library")(self.listing)
        app.get("/api/library/recoveries")(self.recovery_status)
        app.get("/api/library/cover/{key}")(self.cover)
        app.post("/api/library/preview")(self.preview)
        app.post("/api/library/commit")(self.commit)
        app.post("/api/library/manage")(self.manage)
        app.post("/api/library/organize")(self.organize)
        app.post("/api/library/suggest")(self.suggest)
        app.post("/api/library/automatic")(self.automatic)
