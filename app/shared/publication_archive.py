"""Reversible dismissal of a particular historical publication warning."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path


REASONS = {"manual", "superseded", "trashed"}
FIELDS = ("publication_archived", "publication_archive_reason", "publication_archived_at", "publication_restored")


def initialize(db):
    # Keep both decisions on one audit row. A subsequent archive opens a fresh row.
    db.execute("""CREATE TABLE IF NOT EXISTS publication_archives (
        seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, original TEXT NOT NULL,
        observed TEXT NOT NULL, reason TEXT NOT NULL, archived_at REAL NOT NULL,
        closed_at REAL, closed_reason TEXT)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS publication_archive_open
                  ON publication_archives(job_id) WHERE closed_at IS NULL""")
    db.execute("CREATE INDEX IF NOT EXISTS publication_archive_history ON publication_archives(job_id,seq)")


def flags(reason, archived_at):
    return dict(publication_archived=True, publication_archive_reason=reason,
                publication_archived_at=archived_at)


def clear_flags(job):
    for field in FIELDS:
        job.pop(field, None)


def observe(job, roots):
    """Same tuple as DecodeVerifier.stamp, including ctime. None means missing."""
    path = Path(job["output_path"])
    root = next((r for r in roots if path != r and path.is_relative_to(r)), None)
    if root is None or not root.is_dir():
        raise OSError("历史成品共享目录不可用")
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("历史成品路径已变化")
    try:
        resolved = path.resolve()
    except RuntimeError as exc:
        raise ValueError("历史成品路径出现循环重定向") from exc
    if resolved != path:
        raise ValueError("历史成品路径已变化")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not root.is_dir():
            raise OSError("历史成品共享目录不可用")
        return None
    publication = job["publication"]
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or info.st_size != publication["size"] or info.st_mtime_ns != publication["mtime_ns"]):
        raise ValueError("历史成品属性已变化")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def still_matches(job, observed, roots):
    """When a different file appears, the old dismissal must not conceal it."""
    try:
        return json.dumps(observe(job, roots)) == observed
    except OSError:
        # Temporary share failure is not proof that the user changed the file.
        return True
    except (ValueError, RuntimeError, KeyError, TypeError):
        return False


def close(db, keys, reason):
    now = time.time()
    db.executemany("""UPDATE publication_archives SET closed_at=?, closed_reason=?
                      WHERE job_id=? AND closed_at IS NULL""", ((now, reason, key) for key in keys))
