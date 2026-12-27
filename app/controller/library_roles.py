"""Playback-only evidence for duplicate cleanup. Never rebind download ownership."""
from collections import defaultdict
from pathlib import Path

from .catalog import canonical_av_id
from .media_recycle import inside
from .scanner import VIDEO_EXTS, in_recycle_dir


def missing_source(path, roots):
    # An inaccessible share is not evidence of a retired file.
    if (not inside(path, roots) or path.suffix.lower() not in VIDEO_EXTS or in_recycle_dir(path)
            or not path.parent.is_dir() or path.parent.resolve() != path.parent):
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def evidence(rows, tasks, torrents, roots):
    """Require one completed task and an independent, directly seeded survivor."""
    history, seeds = defaultdict(list), defaultdict(list)
    names = {r["path"] for r in rows}
    for t in tasks:
        if t.get("status") == "completed" and t.get("output_path") in names:
            history[t["output_path"]].append(t)
    for digest, torrent in torrents.items():
        if torrent.get("content_path"):
            seeds[torrent["content_path"]].append(digest)

    def independent(r):
        return (len(r["ids"]) == 1 and not r.get("shared") and not r.get("blocked")
                and not r.get("links") and r.get("nlink") == 1 and r["size"] > 0)

    pairs = {}
    for row in rows:
        path = row["path"]
        if (not independent(row) or not row.get("history") or len(history[path]) != 1
                or any(seeds[str(p)] for p in (Path(path), *Path(path).parents))):
            continue
        task, = history[path]
        digest = task.get("torrent_hash")
        number = canonical_av_id(row["number"])
        raw = task.get("input_path")
        if (not digest or not number or number != canonical_av_id(task.get("av_id"))
                or number != canonical_av_id(row.get("av")) or raw != row["history"] or raw == path):
            continue
        for src in rows:
            name = src["path"]
            if (src is row or not independent(src) or src["ids"] == row["ids"]
                    or canonical_av_id(src["number"]) != number or len(seeds[name]) != 1):
                continue
            live, = seeds[name]
            torrent = torrents[live]
            if (torrent.get("progress") != 1 or torrent.get("amount_left") != 0
                    or torrent.get("state") not in {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP", "forcedUP"}):
                continue
            if (raw == name and row.get("binding") == "已完成转码" and row.get("original") == name
                    and digest == live and row.get("hash") == digest):
                pairs[path] = ("playback", name, digest, live)
            elif (len(rows) == 2 and row.get("binding") == "历史转码记录" and not row.get("original")
                  and row.get("reason") == "原片或 qB 路径已变化" and digest not in torrents and not seeds[raw]
                  and not row.get("standard") and not row.get("subscribed") and not row.get("busy")
                  and row.get("ticks") and src.get("ticks") and abs(row["ticks"] - src["ticks"]) <= 10_000_000):
                try:
                    if missing_source(Path(raw), roots):
                        pairs[path] = ("archived", name, digest, live)
                except (OSError, RuntimeError):
                    pass
    return pairs


def assign_roles(group, tasks, torrents, roots):
    rows = group["files"]
    pairs = evidence(rows, tasks, torrents, roots) if any(r.get("history") for r in rows) else {}
    group["pairs"] = pairs
    for r in rows:
        if r["path"] in pairs:
            r["playback_role"] = pairs[r["path"]][0]
        if r.get("seeding"):
            r["roles"].append("做种原片")
        elif r.get("playback_role") == "playback":
            r["roles"].append("关联播放版")
        elif r.get("playback_role") == "archived":
            r["roles"].append("旧播放版 · 原片已离线")
        elif not r.get("pending") and not r.get("history"):
            r["roles"].append("播放版")
