"""Read-only file comparisons. The scan worker hashes, HTTP readers only check stamps."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time


def identity(s):
    # On Windows lstat and fstat may expose different meanings for st_ctime.
    # Use the explicit creation time on both handles and paths.
    change = getattr(s, "st_birthtime_ns", s.st_ctime_ns) if os.name == "nt" else s.st_ctime_ns
    return (s.st_size, s.st_mtime_ns, change, s.st_dev, s.st_ino)


def signature(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_size <= 0:
        raise OSError("非普通视频或文件为空")
    return str(identity(s))


def read_cache(db):
    if not db.exists():
        return {}
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='video_sha256'").fetchone():
            return {p:(stamp, sha) for p, stamp, sha in conn.execute("SELECT path,stamp,sha FROM video_sha256")}
    return {}


def candidates(files):
    sizes = defaultdict(list)
    for f in files:
        if f["size_bytes"] > 0:
            sizes[f["size_bytes"]].append(f["path"])
    return [p for paths in sizes.values() if len(paths) > 1 for p in paths]


def volume(path):
    # Keep one sequential reader per Unraid disk. Other file systems use one reader.
    try:
        return os.getxattr(path, "system.LOCATION")
    except (OSError, AttributeError):
        return b""


def verify_groups(result, db, ensure_active, progress):
    paths = [Path(p) for g in result.groups for p in candidates(
        [{"path":f.path, "size_bytes":f.size_bytes} for f in g.files])]
    if not paths:
        return
    cached = read_cache(db)
    todo = defaultdict(list)
    for p in paths:
        try:
            if cached.get(str(p), (None,))[0] != signature(p):
                todo[volume(p)].append(p)
        except OSError:
            continue
    if not todo:
        return

    def verify(batch):
        with closing(sqlite3.connect(db, timeout=20)) as conn:
            for path in batch:
                ensure_active()
                try:
                    before = signature(path)
                    if path.resolve() != path.absolute():
                        continue
                    digest = hashlib.sha256()
                    last = 0
                    with path.open("rb") as stream:
                        if str(identity(os.fstat(stream.fileno()))) != before:
                            continue
                        while block := stream.read(4 * 1024 * 1024):
                            ensure_active()
                            digest.update(block)
                            if progress and time.monotonic() - last >= 2:
                                progress(result.total_files, result.total_files,
                                         f"SHA-256 · {stream.tell() * 100 // max(path.stat().st_size, 1)}% · {path}")
                                last = time.monotonic()
                        if stream.tell() != os.fstat(stream.fileno()).st_size or signature(path) != before:
                            continue
                    ensure_active()
                    with conn:
                        conn.execute("INSERT OR REPLACE INTO video_sha256 VALUES(?,?,?)",
                                     (str(path), before, digest.hexdigest()))
                except OSError:
                    # Missing, unreadable and changing files never become confirmed matches.
                    continue

    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS video_sha256(path TEXT PRIMARY KEY, stamp TEXT, sha TEXT)")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(verify, todo.values()))


PART = re.compile(r"(?:^|[._ -])(?:cd|disc|disk|dvd|part|pt|vol|ch)[. _-]*(\d{1,3}|[a-d])(?=$|[._ -])", re.I)
SUFFIX = re.compile(r"(?<=\d)(?:[-_ .]H?(\d{1,3})|[-_ .]?([A-D]))(?=$|[._ -])", re.I)


def segments(files):
    explicit, inferred = {}, {}
    for f in files:
        name = Path(f["path"]).stem
        match = PART.search(name)
        if match:
            explicit[f["path"]] = match[1]
        elif re.search(r"(?:^|[-_. ])(?:SP|EXTRA|TRAILER|特典|花絮)(?:$|[-_. ])", name, re.I):
            explicit[f["path"]] = "附加内容"
        elif match := SUFFIX.search(name):
            inferred[f["path"]] = (match[1] or match[2]).upper()
    # A single -C marker usually means subtitles. Require a sequence.
    numbers = {int(n) for n in inferred.values() if n.isdigit() and 0 < int(n) < 100}
    letters = set(inferred.values()) & set("ABCD")
    if any(n + 1 in numbers for n in numbers):
        explicit.update((p, v) for p, v in inferred.items() if v.isdigit() and int(v) in numbers)
    if "B" in letters and len(letters) > 1:
        explicit.update((p, v) for p, v in inferred.items() if v in letters)
    return explicit


def describe_groups(groups, data, tasks):
    history = defaultdict(set)
    for t in tasks:
        a, b = t.get("input_path"), t.get("output_path")
        if t.get("status") == "completed" and a and b and a != b:
            history[a].add(b)
    cached = read_cache((data / "scan_cache.sqlite3").absolute())
    for group in groups:
        files = group["files"]
        paths = {p:f for f in files for p in [f["path"], *f.get("linked_paths", [])]}
        parts = segments(files)
        hashes = defaultdict(list)
        for f in files:
            f["roles"] = []
            if f["path"] in parts:
                f["roles"].append("疑似分段 · " + parts[f["path"]])
        for name in candidates(files):
            try:
                stamp, sha = cached[name]
                if stamp == signature(Path(name)):
                    hashes[sha].append(paths[name])
                else:
                    raise KeyError(name)
            except (KeyError, OSError):
                paths[name]["roles"].append("同大小待校验")
        for a in paths:
            for b in history.get(a, ()):
                if b in paths and paths[a] is not paths[b]:
                    paths[a]["roles"].append("任务原片")
                    paths[b]["roles"].append("转码成品")
        kinds = []
        if parts:
            kinds.append("parts")
        if any("任务原片" in f["roles"] for f in files):
            kinds.append("transcode")
        for sha, same in hashes.items():
            if len(same) > 1:
                for f in same:
                    f["roles"].append("完全重复 · " + sha[:10])
                    f["sha256"] = sha
                if "exact" not in kinds:
                    kinds.append("exact")
        for f in files:
            f["roles"] = list(dict.fromkeys(f["roles"]))
        group["kinds"] = kinds or ["other"]
