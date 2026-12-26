"""Bounded, validated SQLite online snapshots shared by the two installations."""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path

# Never block worker cancellation checkpoints behind a large controller backup.
_locks: dict[str, threading.RLock] = {}
_lock_guard = threading.Lock()


def generations(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_suffix(f".backup{suffix}.sqlite3") for suffix in ("", ".2", ".3"))


def damaged(path: Path, queries: tuple[str, ...], *, snapshot: bool = False) -> bool:
    """Only confirmed corruption counts. Busy/permission/I/O errors must propagate."""
    if path.stat().st_size == 0:
        return True
    mode = "ro&immutable=1" if snapshot else "rw"
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, timeout=1)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                return True
            for query in queries:
                db.execute(query)
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            return True
        if snapshot and str(exc).startswith(("no such table:", "no such column:")):
            return True
        raise
    return False


def latest_valid(path: Path, queries: tuple[str, ...]) -> Path | None:
    for candidate in generations(path):
        if candidate.exists() and not damaged(candidate, queries, snapshot=True):
            return candidate
    return None


def _stop_if_busy(status: int, remaining: int, total: int) -> None:
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise sqlite3.OperationalError("数据库暂时锁定")


def snapshot(db: sqlite3.Connection, path: Path, queries: tuple[str, ...]) -> None:
    """Publish the latest last, keeping the previous newest intact on a write failure."""
    newest, second, third = generations(path)
    pending = path.with_name(f".backup-{uuid.uuid4().hex}.tmp")
    previous = pending.with_suffix(".previous.tmp")
    with _lock_guard:
        lock = _locks.setdefault(path.name, threading.RLock())
    with lock:
        try:
            with closing(sqlite3.connect(pending)) as dest:
                db.backup(dest, pages=256, progress=_stop_if_busy)
                dest.execute("PRAGMA journal_mode=DELETE")
            if damaged(pending, queries, snapshot=True):
                raise sqlite3.DatabaseError("数据库快照校验失败")
            if newest.exists() and not damaged(newest, queries, snapshot=True):
                # Do not link snapshots: in-place damage to one must not affect another.
                shutil.copyfile(newest, previous)
                if second.exists() and not damaged(second, queries, snapshot=True):
                    os.replace(second, third)
                os.replace(previous, second)
            os.replace(pending, newest)
        finally:
            pending.unlink(missing_ok=True)
            previous.unlink(missing_ok=True)


def install_recovery(path: Path, pending: Path, quarantine: Path) -> None:
    """Caller must have exclusive ownership of this stopped database."""
    moved = []
    try:
        for suffix in ("-wal", "-shm", "-journal", ""):
            old = Path(str(path) + suffix)
            if old.exists():
                target = Path(str(quarantine) + suffix)
                old.rename(target)
                moved.append((old, target))
        os.replace(pending, path)
    except OSError:
        for old, target in reversed(moved):
            target.rename(old)
        raise
