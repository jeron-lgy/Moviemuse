"""Durable, non-destructive review of the original playback binding.

Review is independent from download ownership, queue execution and manual rebind.
The journal is append-only. No Jellyfin ID, path, torrent or media file is changed.
"""
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from ..catalog import canonical_av_id
from ..subscription_status import subscription_is_in_library
from . import history_links, resident, trial
from .subscription_review import fingerprint

CODES = {"ok": "播放已确认", "version": "生效版本与播放关联不一致", "owner": "其他记录占用播放源",
         "missing": "播放文件缺失", "unknown": "原播放条目未核实", "wash": "洗版仍需处理",
         "job": "存在未解决的任务冲突"}
QUEUED = {"waiting_worker", "ready_to_run", "paused"}
ROOTS = ("/media/study3/", "/media/study_h265/", "/media/processed/", "/media/moviemuse/library/")


def file_stamp(path):
    if not path or not path.startswith(ROOTS) or ".." in Path(path).parts:
        return None
    try:
        stat = Path(path).stat()
        return [stat.st_size, stat.st_mtime_ns] if Path(path).is_file() else None
    except OSError:
        return None


class Context:
    """Read the queue, versions and owners once per snapshot, including aliases."""
    def __init__(self, conn):
        self.tasks = defaultdict(list)
        self.versions = defaultdict(list)
        self.owners = defaultdict(set)
        self.bindings = {}
        for row in conn.execute("SELECT av_id,id,status,error_code,input_path,output_path,supersede_path,"
                                "updated_at FROM postprocess_tasks ORDER BY id"):
            av = canonical_av_id(row[0])
            self.tasks[av].append(tuple(row[1:]))
            for path in row[4:7]:
                if path:
                    self.owners[path].add(av)
        for av, key, path, status in conn.execute("SELECT av_id,id,path,status FROM media_versions ORDER BY id"):
            av = canonical_av_id(av)
            self.versions[av].append((key, path, status))
            self.owners[path].add(av)
        for av, raw in conn.execute("SELECT id,data FROM subscription_av"):
            row = json.loads(raw)
            self.bindings[av] = binding(row)
            for key in ("jellyfin_path", "jellyfin_item_id"):
                if row.get(key):
                    self.owners[row[key] if key == "jellyfin_path" else row[key].lower()].add(canonical_av_id(av))

    def foreign(self, av, path, item):
        return sorted((self.owners.get(path, set()) | self.owners.get(item.lower(), set())) - {canonical_av_id(av)})

    def signature(self, av):
        row = self.bindings.get(av)
        if not row:
            return ""
        key = canonical_av_id(av)
        return fingerprint([row, self.tasks[key], self.versions[key],
                            self.foreign(av, row["jellyfin_path"], row["jellyfin_item_id"])])


def binding(row):
    return {k: row.get(k) or "" for k in ("jellyfin_path", "jellyfin_item_id", "qb_hash", "library_status",
                                          "status", "download_status", "library_confirmation_source")} | {
        "wash": (row.get("wash") or {}).get("status") or ""}


def chinese(stream):
    lang = (stream.get("Language") or "").lower()
    title = " ".join(str(stream.get(k) or "") for k in ("Title", "DisplayTitle", "Path"))
    return stream.get("Type") == "Subtitle" and (
        lang.split("-")[0] in {"zh", "chi", "zho", "chs", "cht", "cmn"}
        or re.search(r"中文|简中|繁中|简体|繁体|(?:^|[. _-])(?:chs|cht|zh|zho|chi)(?:[. _-]|$)", title, re.I))


def assess(ctx, row, stored, finding, client):
    """Validate only the exact stored item. A lookup by title never proves ownership."""
    av = row["id"]
    key = canonical_av_id(av)
    item = row.get("jellyfin_item_id") or ""
    path = row.get("jellyfin_path") or ""
    stamp = file_stamp(path)
    sources = (stored or {}).get("MediaSources") or []
    source = sources[0] if len(sources) == 1 else {}
    streams = source.get("MediaStreams") or []
    video = next((s for s in streams if s.get("Type") == "Video" and not s.get("IsExternal")), {})
    codec = str(video.get("Codec") or "").lower()
    size = source.get("Size")
    readable = bool(stamp and subscription_is_in_library(row) and stored and stored.get("Id") == item
                    and stored.get("Path") == path == source.get("Path") and not source.get("IsRemote")
                    and not stored.get("IsFolder") and type(size) is int and size == stamp[0] and size > 0
                    and history_links.ID.fullmatch(item) and history_links.ID.fullmatch(source.get("Id") or "")
                    and codec and (trial.matches_title(av, {"title":Path(path).name}) or Path(path).parent.name == av)
                    and history_links.available(client, item, source["Id"], size))
    active = [p for _, p, status in ctx.versions[key] if status == "active"]
    states = {t[1] for t in ctx.tasks[key]}
    foreign = ctx.foreign(av, path, item)
    if path and path.startswith(ROOTS) and stamp is None:
        reason = "missing"
    elif foreign:
        reason = "owner"
    elif not readable:
        reason = "unknown"
    elif (row.get("wash") or {}).get("status") in ("requested", "downloading", "error"):
        reason = "wash"
    elif active and active != [path]:
        reason = "version"
    elif "conflict" in states:
        reason = "job"
    else:
        reason = "ok"
    captions = any(chinese(s) for s in streams)
    processing = "未核验"
    if readable:
        processing = ("AV1" if codec == "av1" else codec.upper() + " · 待转码")
        processing += " · 中文字幕" if captions else " · 未识别中文字幕"
        if states & QUEUED:
            processing += " · 有排队任务"
    receipt = dict(code=reason, reason=CODES[reason], path=path, stamp=stamp, playable=readable,
                   processing=processing, codec=codec, captions=captions, qb=finding["qb"],
                   signature=ctx.signature(av), active=active, foreign=foreign)
    finding.update(_audit=receipt, audit_code=reason, playback_verified=readable, processing=processing,
                   needs_transcode=readable and codec != "av1", needs_subtitle=readable and not captions,
                   active_paths=active, options=finding.get("options", []))
    if reason == "ok":
        # Preserve a concrete pending metadata repair, discard informational tiers.
        if finding["action"] not in {"align", "repair"}:
            finding.update(tier="", action="keep", reason=CODES[reason] + " · " + processing)
    elif finding["action"] not in {"choose", "relocate", "rebind"} or reason in {"owner","version","job","wash"}:
        finding.update(tier="E", action="review", reason=CODES[reason] + "，保留原关联")
    return finding


@lru_cache(maxsize=2048)
def observed_stamp(path, minute):
    # Bound disk lookups during task polling. Confirmation always uses a fresh stat.
    return file_stamp(path)


def saved(post):
    with post._connect() as conn:
        data = conn.execute("SELECT av_id, payload FROM history_reviews WHERE seq IN "
                            "(SELECT MAX(seq) FROM history_reviews GROUP BY av_id)").fetchall()
        if not data:
            return {}
        ctx = Context(conn)
    result = {}
    for av, raw in data:
        receipt = json.loads(raw)
        if receipt["signature"] != ctx.signature(av):
            if av in ctx.bindings:
                result[av] = dict(receipt, code="unknown", reason="关联或任务已变化，请重新核对", playable=False)
            continue
        if receipt["stamp"] != observed_stamp(receipt["path"], int(time.monotonic() // 60)):
            receipt.update(code="unknown", reason="文件状态已变化，请重新核对", playable=False)
        result[av] = receipt
    return result


def persist(post, expected, fresh):
    """Commit just the reviewed snapshot. Changed, missing or newly managed items are skipped."""
    latest = {entry["id"]: entry.get("_audit") for entry in fresh}
    results = []
    batch = uuid4().hex
    with trial.LOCK, post._connect() as conn:
        managed = {j["av"] for j in resident.jobs() if j.get("hash") or j["phase"] not in resident.TERMINAL}
        conn.execute("BEGIN IMMEDIATE")
        ctx = Context(conn)
        for entry in expected:
            av = entry["id"]
            receipt = latest.get(av)
            ok = bool(receipt and receipt == entry.get("_audit") and av not in managed
                      and receipt["signature"] and ctx.signature(av) == receipt["signature"]
                      and receipt["stamp"] == file_stamp(receipt["path"]))
            if ok:
                raw = json.dumps(receipt, sort_keys=True, ensure_ascii=False)
                previous = conn.execute("SELECT payload FROM history_reviews WHERE av_id=? ORDER BY seq DESC LIMIT 1",
                                        (av,)).fetchone()
                if not previous or previous[0] != raw:
                    conn.execute("INSERT INTO history_reviews(av_id,batch,checked,payload) VALUES(?,?,?,?)",
                                 (av, batch, time.time(), raw))
            results.append(dict(id=av, ok=ok, message=receipt["reason"] if ok else "记录已变化，需重新核对"))
    return results


def presentation(receipt):
    ok = receipt["code"] == "ok"
    parts = [receipt["processing"] if ok else receipt["reason"], history_links.QB_NOTES[receipt["qb"]]]
    if not ok and receipt["playable"]:
        parts.insert(0, "原条目可播")
    return dict(action="keep" if ok else "review", tier="" if ok else "E",
                reason=" · ".join(parts), qb=receipt["qb"], playback_verified=receipt["playable"],
                audited=True, processing=receipt["processing"], audit_code=receipt["code"],
                needs_transcode=receipt["codec"] != "av1", needs_subtitle=not receipt["captions"])
