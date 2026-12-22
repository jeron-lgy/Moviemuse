"""Controller upgrade gate. No service constructors or migrations before the snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..shared import sqlite_snapshots
from ..shared.transcode_storage import SpaceReservation, check_space
from .database_backups import check_before_start
from .dependencies import ControllerServices

# Bump when the next incompatible migration needs an operator review.
_RELEASE = 10


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _approved(db: sqlite3.Connection) -> bool:
    return _has_table(db, "moviemuse_upgrades") and bool(db.execute(
        "SELECT 1 FROM moviemuse_upgrades WHERE release=?", (_RELEASE,)
    ).fetchone())


def _snapshot(data: Path, source: sqlite3.Connection | None) -> dict:
    """Keep pre-migration files outside the rotating, current-schema snapshot set."""
    folder = data / f"pre-upgrade-v{_RELEASE}"
    folder.mkdir(mode=0o700, exist_ok=True)
    legacy = data / "subscriptions.json"
    size = legacy.stat().st_size if legacy.exists() else 0
    if source is not None:
        size += source.execute("PRAGMA page_count").fetchone()[0] * source.execute("PRAGMA page_size").fetchone()[0]
    counts = {}
    pending = []
    with SpaceReservation(size) as reserve, tempfile.TemporaryDirectory(dir=folder) as tmp:
        check_space(folder / "subscriptions.sqlite3", data, reservation=reserve, database_only=True)
        directory = Path(tmp)
        if source is not None:
            # Older installations may not yet have the current postprocessing tables.
            target = directory / "subscriptions.sqlite3"
            sqlite_snapshots.snapshot(source, target, ())
            sqlite_snapshots.generations(target)[0].rename(target)
            with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as saved:
                if saved.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("升级前快照完整性校验失败")
                if _has_table(saved, "postprocess_tasks"):
                    # Partial legacy schemas can contain just an ID. Do not run
                    # PostprocessService's ALTER TABLE merely to render the review.
                    columns = {row[1] for row in saved.execute("PRAGMA table_info(postprocess_tasks)")}
                    status = "COALESCE(status,'unknown')" if "status" in columns else "'unknown'"
                    counts = dict(saved.execute(f"SELECT {status},count(*) FROM postprocess_tasks GROUP BY 1"))
                    pending = [dict(id=i, status=s) for i, s in saved.execute(
                        f"SELECT id,{status} FROM postprocess_tasks WHERE {status} NOT IN "
                        "('completed','ignored','failed','expired','conflict') ORDER BY id LIMIT 100"
                    )]
        if legacy.exists():
            raw = legacy.read_bytes()
            if source is None and not isinstance(json.loads(raw), dict):
                raise ValueError("历史订阅文件无效")
            (directory / legacy.name).write_bytes(raw)
        hashes = {p.name: _digest(p) for p in sorted(directory.iterdir())}
        fingerprint = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        dest = folder / fingerprint
        if dest.exists():
            if any(_digest(dest / name) != value for name, value in hashes.items()):
                raise sqlite3.DatabaseError("升级前备份已损坏，拒绝覆盖或继续升级")
        else:
            directory.rename(dest)
    return {"fingerprint": fingerprint, "backup": dest.relative_to(data).as_posix(),
            "counts": counts, "pending": pending}


def prepare_controller(data: Path, services: ControllerServices) -> dict | None:
    """Return review details to pause startup, or initialize a fresh/approved installation."""
    data = data.absolute()
    mode = os.getenv("MOVIEMUSE_SAFE_MODE", "0").strip().lower()
    if mode not in {"0", "1", "true", "false"}:
        raise ValueError("MOVIEMUSE_SAFE_MODE 必须为 0 或 1")
    forced = mode in {"1", "true"}
    check_before_start(data)
    path = data / "subscriptions.sqlite3"
    pending = data / f"pre-upgrade-v{_RELEASE}" / "review-required"
    review = None
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            if not forced and not pending.exists() and _approved(db):
                return None
            review = _snapshot(data, db)
    elif pending.exists() and pending.read_text(encoding="ascii") == "sqlite":
        raise sqlite3.DatabaseError("待核对的升级数据库已丢失，禁止自动创建空库")
    elif (data / "subscriptions.json").exists():
        review = _snapshot(data, None)
    elif pending.exists():
        raise sqlite3.DatabaseError("待核对的升级数据已丢失，禁止自动创建空库")
    if forced or (review and os.getenv("MOVIEMUSE_UPGRADE_APPROVAL") != review["fingerprint"]):
        if review:
            pending.write_text("sqlite" if path.exists() else "json", encoding="ascii")
        return {"forced": forced, **(review or {})}

    services.subscriptions()
    services.postprocess()
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS moviemuse_upgrades (release INTEGER PRIMARY KEY, snapshot TEXT)")
        db.execute("INSERT OR REPLACE INTO moviemuse_upgrades VALUES (?, ?)",
                   (_RELEASE, review["fingerprint"] if review else "fresh"))
    pending.unlink(missing_ok=True)
    return None
