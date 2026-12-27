"""Cover catalog, Jellyfin removal inbox and reviewed batch actions."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse, Response

from ..shared.runtime import settings
from .catalog import canonical_av_id
from .media_cleanup import Inventory, finished
from .media_clients import MediaClients, Refused, check
from .media_recycle import Recycle, RETENTION, inside, save_json
from .scan import exclusions, playback_dirs
from .scan_state import scan_cache
from .scanner import VIDEO_EXTS, detect_catalog_number, find_cover
from .subscriptions import resident, trial
from .subscriptions.acquisition import subscription_download_lock


def key_for(path):
    return hashlib.sha256(str(path).encode()).hexdigest()[:32]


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
                block=row["block"], unsubscribe=bool(row["subscription"]), missing=row["pending"],
                files=[{k:f[k] for k in ("path","role","size","links")} for f in row["files"]])


class MediaLibrary:
    def __init__(self, services, connect=MediaClients):
        self.services = services
        self.connect = connect
        self.lock = threading.RLock()
        self.cards = {}
        self.tokens = {}
        self.loaded = 0
        self.notes = []

    def client(self):
        return self.connect(self.services.system_settings().get())

    def recycle(self):
        roots, trash, data = settings()
        return Recycle(data, trash, roots, self.services.subscriptions())

    def removals(self, client, recycle, roots, jobs):
        """Only report missing files previously seen on healthy mounts and absent from Jellyfin."""
        store = recycle.dir.parent / "library-observed.json"
        before = json.loads(store.read_bytes()) if store.exists() else {}
        observed = dict(before)
        pending = []
        known = {r["path"] for r in recycle.entries()
                 if r["state"] != "restored" and r["mode"] != "source"}
        refs = {r["jellyfin_path"]:(r["id"], r["jellyfin_item_id"], r["qb_hash"])
                for r in recycle.subs.get_subscribed_av()
                if r.get("jellyfin_path") and r.get("jellyfin_item_id") and r.get("qb_hash")}
        for name, values in finished(jobs).items():
            if len(values) == 1:
                job = values[0][0]
                refs.setdefault(name, (job["av"], job["record"]["item"], job["hash"]))
        uid = torrents = None
        for name, (av, item, digest) in refs.items():
            path = Path(name)
            if not inside(path, roots) or path.is_symlink():
                continue
            key = key_for(path)
            signature = [item, digest]
            last = before.get(key, [])
            if path.is_file():
                if path.stat().st_nlink > 1:
                    if torrents is None:
                        torrents = client.torrents()
                    original = (torrents.get(digest) or {}).get("content_path")
                    if (original and original != name and inside(Path(original), settings()[0])
                            and Path(original).is_file() and path.samefile(original)):
                        signature.append(original)
                observed[key] = signature
            elif (last[:2] == signature and name not in known and path.parent.parent.is_dir()
                  and not path.exists()):
                uid = uid or client.user()
                if client.missing(uid, item):
                    pending.append(dict(card_for(path, av), ids=[item], pending=True, hash=digest,
                                        original=last[2] if len(last) > 2 else ""))
        if observed != before:
            save_json(store, observed)
        return pending

    def poll(self):
        with self.lock, closing(self.client()) as client:
            roots, trash, _ = settings()
            items = self.removals(client, self.recycle(), playback_dirs(roots, trash), resident.jobs())
            old = {c["key"] for c in self.cards.values() if c.get("pending")}
            if old != {c["key"] for c in items}:
                self.loaded = 0

    def collect(self, client, recycle):
        roots, trash, data = settings()
        playback = playback_dirs(roots, trash)
        jobs = resident.jobs()
        ready = finished(jobs)
        cards, notes = {}, []
        scan_cache.configure(data)
        scan = scan_cache.snapshot().result
        if scan:
            for f in scan.files:
                for path in [f.path, *map(Path, f.linked_paths)]:
                    if not inside(path, roots) or inside(path, exclusions(roots, trash)):
                        continue
                    cards[str(path)] = dict(card_for(path), size=f.size_bytes, group=f.group_key, scan=True,
                                            codec="")
        try:
            for item, source, name in client.catalog(playback):
                path = Path(name)
                if not inside(path, playback) or path.suffix.lower() not in VIDEO_EXTS:
                    continue
                card = cards.setdefault(name, card_for(path))
                user = item.get("UserData") or {}
                card.update(name=item.get("Name") or card["name"], date=item.get("DateCreated") or "",
                            watched=card["watched"] or bool(user.get("Played")),
                            favorite=card["favorite"] or bool(user.get("IsFavorite")),
                            size=source.get("Size") or card["size"],
                            codec=next((s.get("Codec","") for s in source.get("MediaStreams") or []
                                        if s.get("Type") == "Video"), ""))
                if item["Id"] not in card["ids"]:
                    card["ids"].append(item["Id"])
        except (httpx.HTTPError, Refused) as exc:
            notes.append(error(exc))
        try:
            seeds = {t["content_path"]:h for h,t in client.torrents().items() if t.get("content_path")}
        except (httpx.HTTPError, Refused) as exc:
            notes.append(error(exc))
            seeds = {}
        # Jellyfin and the scan cache can both outlive a file. Derive identity and size
        # from the mounted file before it becomes selectable, including Jellyfin-only paths.
        aliases = defaultdict(list)
        for path, card in list(cards.items()):
            p = Path(path)
            try:
                if not p.is_file() or p.is_symlink():
                    del cards[path]
                    continue
                info = p.stat()
            except OSError:
                del cards[path]
                continue
            card["size"] = info.st_size
            identity = (info.st_dev, info.st_ino) if info.st_nlink > 1 and info.st_ino else path
            aliases[identity].append(path)
            if path in ready:
                job = ready[path][-1][0]
                card.update(standard=True, av=job["av"])
                if job["hash"] in seeds.values():
                    card["hash"] = job["hash"]
            elif path in seeds:
                card["hash"] = seeds[path]
            card["group"] = canonical_av_id(card["av"]) or card["group"] or path
        for names in aliases.values():
            for path in names:
                cards[path].update(physical=names[0], links=[p for p in names if path != p])
        groups = Counter(group for group, _ in {(c["group"], c.get("physical",p)) for p,c in cards.items()})
        for card in cards.values():
            card["versions"] = groups[card["group"]]
        try:
            for pending in self.removals(client, recycle, playback, jobs):
                cards[pending["path"]] = pending
        except (httpx.HTTPError, Refused) as exc:
            notes.append(error(exc))
        self.notes = notes
        self.cards = {c["key"]:c for c in cards.values()}
        self.loaded = time.time()

    def listing(self, refresh: bool = False):
        with self.lock:
            recycle = self.recycle()
            if refresh or self.loaded < time.time() - 300:
                with closing(self.client()) as client:
                    self.collect(client, recycle)
            trash = [dict(public(r), key=r["key"], state=r["state"], created=r["created"],
                          purge_at=r["created"]+RETENTION) for r in recycle.entries()
                     if r["state"] not in {"restored","purged"}]
            return dict(items=list(self.cards.values()), trash=sorted(trash,key=lambda r:-r["created"]),
                        blocks=list(recycle.subs.download_exclusions().values()), notes=self.notes, at=self.loaded)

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
        plans, skipped, used = [], [], set()
        with self.lock, closing(self.client()) as client:
            try:
                inv = Inventory(self.services, *settings()[:2], client)
            except Exception as exc:
                raise HTTPException(409, error(exc)) from exc
            for key in dict.fromkeys(keys):
                card = self.cards.get(key)
                try:
                    check(card, "选片已失效，请刷新")
                    plan = inv.plan(card, mode, payload.get("block") is True)
                    paths = {f["path"] for f in plan["files"]}
                    check(not used.intersection(paths), "与已选版本共享文件，请分开核对")
                    used.update(paths)
                    plans.append((card, plan))
                except Exception as exc:
                    skipped.append(dict(path=(card or {}).get("path",key), reason=error(exc)))
            token = uuid4().hex
            self.tokens = {k:v for k,v in list(self.tokens.items())[-10:] if v[0]>time.time()}
            self.tokens[token] = (time.time()+600, plans)
            return dict(token=token, items=[public(p) for _,p in plans], skipped=skipped)

    def commit(self, payload: dict):
        if payload.get("confirm") is not True:
            raise HTTPException(400, "请确认清单")
        with self.lock, closing(self.client()) as client:
            until, plans = self.tokens.pop(str(payload.get("token")), (0, []))
            if time.time() > until or not plans:
                raise HTTPException(409, "清单已失效，请重新预览")
            recycle = self.recycle()
            done, skipped = [], []
            for card, plan in plans:
                try:
                    with subscription_download_lock(card["av"]), trial.LOCK:
                        inv = Inventory(self.services, *settings()[:2], client)
                        current = inv.plan(card, plan["mode"], plan["block"])
                        check(current == plan, "清单已变化，请重新预览")
                        done.append(recycle.put(plan, client))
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
                    file = recycle.dir.parent / "library-observed.json"
                    observed = json.loads(file.read_bytes())
                    observed.pop(key, None)
                    save_json(file, observed)
                else:
                    row = recycle.read(key)
                    with subscription_download_lock(row["av"]), trial.LOCK:
                        if op == "restore":
                            recycle.restore(row, client)
                        elif op == "purge":
                            recycle.purge(row)
                        else:
                            raise Refused("未知操作")
            except Exception as exc:
                raise HTTPException(409, error(exc)) from exc
            self.loaded = 0
            return dict(ok=True, warning=self.refresh(client) if op == "restore" else "")

    def register(self, app, queue):
        if queue:
            queue.check_deletions = self.poll
        app.get("/api/library")(self.listing)
        app.get("/api/library/cover/{key}")(self.cover)
        app.post("/api/library/preview")(self.preview)
        app.post("/api/library/commit")(self.commit)
        app.post("/api/library/manage")(self.manage)
