"""Post-processing task and managed media version storage."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..shared.log_service import append_json_log
from ..shared.transcode_output import file_identity
from .catalog import canonical_av_id
from .scanner import detect_catalog_number


DEFAULT_POSTPROCESS_DOWNLOAD_DIR = "/media/downloads"
DEFAULT_POSTPROCESS_OUTPUT_DIR = "/media/processed"


def automation_since(settings: dict[str, Any]) -> int:
    """An absent boundary preserves the original full-queue behavior."""
    if "automation_since" not in settings:
        return 0
    value = settings["automation_since"]
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("自动任务起始时间无效，已阻止自动处理")
    return value


def in_automation_window(created_at: Any, since: int) -> bool:
    if not since:
        return True
    # Untrusted qB timestamps may be missing. Never substitute the time of the scan.
    return (type(created_at) in (int, float) and since <= created_at < 2**63
            and math.isfinite(created_at))


def queue_resume_time(task: dict[str, Any]) -> float:
    value = (task.get("data") or {}).get("queue_resumed_at")
    return value if in_automation_window(value, 1) else 0


def task_in_automation_window(task: dict[str, Any], since: int) -> bool:
    """An explicit resume applies to one task, never to old feeds or download bindings."""
    return in_automation_window(task.get("created_at"), since) or queue_resume_time(task) >= since


DEFAULT_POSTPROCESS_SETTINGS: dict[str, Any] = {
    "auto_transcode_enabled": os.getenv("MOVIEMUSE_STANDARD") == "1",
    "auto_subtitle_enabled": os.getenv("MOVIEMUSE_STANDARD") == "1",
    "worker_auto_run": False,
    "external_qb_adopt_enabled": False,
    "external_qb_trash_source_enabled": False,
    "download_dir": str(Path(os.getenv("POSTPROCESS_DOWNLOAD_DIR", DEFAULT_POSTPROCESS_DOWNLOAD_DIR))),
    "output_dir": str(Path(os.getenv("POSTPROCESS_OUTPUT_DIR", DEFAULT_POSTPROCESS_OUTPUT_DIR))),
    "target_codec": "av1",
    "target_encoder": "av1_nvenc",
    "crf": 36,
    "preset": "p1",
    "preset_flag": "-preset",
    "ffmpeg_mode": "standard",
    "ffmpeg_standard_enabled": True,
    "ffmpeg_custom_enabled": False,
    "ffmpeg_custom_template": "",
    "custom_encoding_presets": [],
    "allowed_categories": ["moviemuse"],
    "required_tags": ["moviemuse", "auto-postprocess", "jav"],
    "max_concurrency": 1,
}


TERMINAL_TASK_STATUSES = {"archived", "completed", "failed", "ignored", "expired", "conflict"}
WORKER_ACTIVE_TASK_STATUSES = {
    "dispatching", "sent_to_worker", "transcoding", "cancel_pending", "worker_done",
    "transcode_validating", "transcode_done", "subtitle_processing", "subtitle_validating",
}


DISPATCH_PEER_STATUSES = WORKER_ACTIVE_TASK_STATUSES | {
    "waiting_worker", "ready_to_run", "version_validating", "jellyfin_refreshing",
    "torrent_pushed", "downloading", "downloaded",
}


def _dispatch_conflicts(conn: sqlite3.Connection, retry_id: str = "", *, include_retries=False) -> set[str]:
    """Check the whole queue, including unselected peers and other task sources."""
    marks = ",".join("?" for _ in DISPATCH_PEER_STATUSES)
    rows = conn.execute(
        f"""SELECT id, av_id FROM postprocess_tasks
            WHERE status IN ({marks}) OR id = ?
               OR (status = 'waiting_input' AND (torrent_hash != '' OR input_path != ''))""",
        (*DISPATCH_PEER_STATUSES, retry_id),
    )
    groups: dict[str, list[str]] = {}
    for row in rows:
        key = canonical_av_id(row["av_id"])
        if key:
            groups.setdefault(key, []).append(row["id"])
    blocked = {task_id for peers in groups.values() if len(peers) > 1 for task_id in peers}
    if include_retries and groups:
        # A failed attempt would join the queue on retry. Historical attempts
        # never block each other or an otherwise runnable task.
        for row in conn.execute("SELECT id, av_id, status FROM postprocess_tasks"):
            if (row["status"] in TERMINAL_TASK_STATUSES - {"completed"}
                    and canonical_av_id(row["av_id"]) in groups):
                blocked.add(row["id"])
    return blocked


class WorkerCapacityFull(Exception):
    """No slot was available at the instant of the write."""


def _worker_count(conn: sqlite3.Connection) -> int:
    placeholders = ",".join("?" for _ in WORKER_ACTIVE_TASK_STATUSES)
    return conn.execute(
        f"SELECT COUNT(*) FROM postprocess_tasks WHERE status IN ({placeholders}) "
        "AND NOT (status = 'cancel_pending' AND COALESCE(error_code, '') = 'worker_cancel_review')",
        tuple(WORKER_ACTIVE_TASK_STATUSES),
    ).fetchone()[0]


def _has_resumed_subtitle(conn: sqlite3.Connection) -> bool:
    # A release of an old download can opt into yielding its encoder once ASR owns it.
    for row in conn.execute("SELECT data_json FROM postprocess_tasks WHERE status='subtitle_processing'"):
        data = row_json(row, "data_json")
        if (data.get("queue_overlap_subtitles") is True and data.get("subtitle_job_id")
                and queue_resume_time({"data": data})):
            return True
    return False


def _check_worker_capacity(conn: sqlite3.Connection, limit: int, *, overlap_subtitles: bool = False) -> None:
    active = _worker_count(conn)
    if active < limit:
        return
    # Recheck this inside the claim transaction. At most one additional job can
    # enter, even if two scheduler ticks observe the same free encoder.
    if overlap_subtitles and active == limit and limit >= 2 and _has_resumed_subtitle(conn):
        return
    raise WorkerCapacityFull


POSTPROCESS_TABLE_COLUMNS: dict[str, dict[str, str]] = {
    "media_versions": {
        "av_id": "TEXT NOT NULL DEFAULT ''",
        "path": "TEXT NOT NULL DEFAULT ''",
        "source_type": "TEXT NOT NULL DEFAULT ''",
        "codec": "TEXT NOT NULL DEFAULT ''",
        "has_chinese_subtitle": "INTEGER NOT NULL DEFAULT 0",
        "status": "TEXT NOT NULL DEFAULT 'ready'",
        "generated_by": "TEXT NOT NULL DEFAULT 'moviemuse'",
        "file_size": "INTEGER NOT NULL DEFAULT 0",
        "file_hash": "TEXT NOT NULL DEFAULT ''",
        "mtime": "REAL NOT NULL DEFAULT 0",
        "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_at": "REAL NOT NULL DEFAULT 0",
        "activated_at": "REAL NOT NULL DEFAULT 0",
        "trashed_at": "REAL NOT NULL DEFAULT 0",
    },
    "postprocess_tasks": {
        "av_id": "TEXT NOT NULL DEFAULT ''",
        "task_type": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'created'",
        "source_version_id": "TEXT NOT NULL DEFAULT ''",
        "supersede_version_id": "TEXT NOT NULL DEFAULT ''",
        "supersede_path": "TEXT NOT NULL DEFAULT ''",
        "torrent_hash": "TEXT NOT NULL DEFAULT ''",
        "input_path": "TEXT NOT NULL DEFAULT ''",
        "output_path": "TEXT NOT NULL DEFAULT ''",
        "target_codec": "TEXT NOT NULL DEFAULT ''",
        "needs_subtitle": "INTEGER NOT NULL DEFAULT 0",
        "error_code": "TEXT NOT NULL DEFAULT ''",
        "error_message": "TEXT NOT NULL DEFAULT ''",
        "data_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_at": "REAL NOT NULL DEFAULT 0",
        "updated_at": "REAL NOT NULL DEFAULT 0",
        "finished_at": "REAL NOT NULL DEFAULT 0",
    },
    "qb_torrents": {
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "av_id": "TEXT NOT NULL DEFAULT ''",
        "category": "TEXT NOT NULL DEFAULT ''",
        "tags": "TEXT NOT NULL DEFAULT ''",
        "save_path": "TEXT NOT NULL DEFAULT ''",
        "content_path": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT ''",
        "progress": "REAL NOT NULL DEFAULT 0",
        "size": "INTEGER NOT NULL DEFAULT 0",
        "state": "TEXT NOT NULL DEFAULT ''",
        "data_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_at": "REAL NOT NULL DEFAULT 0",
        "completed_at": "REAL NOT NULL DEFAULT 0",
        "updated_at": "REAL NOT NULL DEFAULT 0",
    },
    "task_events": {
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "level": "TEXT NOT NULL DEFAULT 'info'",
        "stage": "TEXT NOT NULL DEFAULT ''",
        "message": "TEXT NOT NULL DEFAULT ''",
        "data_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_at": "REAL NOT NULL DEFAULT 0",
    },
}


REVIEW_CODES = {"worker_output_unconfirmed", "worker_done_output_missing", "transcode_validation_failed"}
INTERRUPTED_CODES = {"controller_interrupted", "activation_interrupted", "recovery_check_required"}


def _record_product(conn: sqlite3.Connection, task: dict[str, Any]) -> None:
    """Snapshot only review metadata. Never stat network files inside this transaction."""
    if not task["output_path"] or Path(task["output_path"]) == Path(task["input_path"]):
        return
    data = task["data"]
    result = data.get("worker_result") or {}
    receipt = data.get("worker_done") or {}
    if task["error_code"] not in REVIEW_CODES and not (receipt and task["error_code"] in INTERRUPTED_CODES):
        return
    attempt = data.get("worker_job_id") or result.get("job_id") or receipt.get("job_id") or ""
    digest = receipt.get("output_sha256") or result.get("output_sha256") or ""
    review = data.get("output_review") or {}
    kept = review.get("job_id") == attempt and review.get("path") == task["output_path"]
    conn.execute("""
        INSERT OR IGNORE INTO unconfirmed_products
        (artifact_id, task_id, job_id, av_id, worker_id, input_path, output_path, target_codec,
         error_code, finished_at, output_sha256, kept_stamp, kept_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (uuid.uuid4().hex, task["id"], attempt, task["av_id"], data.get("worker_id", ""),
          task["input_path"], task["output_path"], task["target_codec"], task["error_code"], task["finished_at"],
          digest if isinstance(digest, str) else "",
          review.get("stamp", "") if kept else "", review.get("time", 0) if kept else 0))


def inferred_record_av_id(record: dict[str, Any]) -> str:
    direct_value = record.get("av_id") if "av_id" in record else record.get("id")
    direct = canonical_av_id(direct_value)
    if direct:
        return direct
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    candidates = [
        record.get("path"),
        record.get("input_path"),
        record.get("output_path"),
        record.get("content_path"),
        data.get("mteam_keyword"),
        data.get("selected_torrent_title"),
        data.get("qb_name"),
        data.get("title"),
    ]
    for candidate in candidates:
        detected = detect_catalog_number(str(candidate or ""))
        if detected:
            return canonical_av_id(detected)
    return ""


class PostprocessService:
    def __init__(self, data_dir: Path):
        self.db_file = data_dir / "subscriptions.sqlite3"
        self.log_file = data_dir / "system_logs.jsonl"
        self._log_lock = threading.RLock()
        self._task_lock = threading.RLock()
        self._event_lock = threading.RLock()
        self._event_write_count = 0
        data_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.prune_events()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_file)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("""CREATE TABLE IF NOT EXISTS history_reviews (
                seq INTEGER PRIMARY KEY, av_id TEXT NOT NULL, batch TEXT NOT NULL,
                checked REAL NOT NULL, payload TEXT NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS history_review_av ON history_reviews(av_id,seq)")
            # The failure import reads tasks and writes their product records. Acquire the write
            # transaction before opening its cursor so a concurrent poll cannot invalidate the snapshot.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_versions (
                    id TEXT PRIMARY KEY,
                    av_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    codec TEXT NOT NULL DEFAULT '',
                    has_chinese_subtitle INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ready',
                    generated_by TEXT NOT NULL DEFAULT 'moviemuse',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    file_hash TEXT NOT NULL DEFAULT '',
                    mtime REAL NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    activated_at REAL NOT NULL DEFAULT 0,
                    trashed_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS postprocess_tasks (
                    id TEXT PRIMARY KEY,
                    av_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source_version_id TEXT NOT NULL DEFAULT '',
                    supersede_version_id TEXT NOT NULL DEFAULT '',
                    supersede_path TEXT NOT NULL DEFAULT '',
                    torrent_hash TEXT NOT NULL DEFAULT '',
                    input_path TEXT NOT NULL DEFAULT '',
                    output_path TEXT NOT NULL DEFAULT '',
                    target_codec TEXT NOT NULL DEFAULT '',
                    needs_subtitle INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    data_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS qb_torrents (
                    torrent_hash TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    av_id TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    save_path TEXT NOT NULL DEFAULT '',
                    content_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    progress REAL NOT NULL DEFAULT 0,
                    size INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT '',
                    data_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    completed_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    level TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    message TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS postprocess_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._migrate_schema(conn)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS unconfirmed_products (
                    artifact_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, job_id TEXT NOT NULL,
                    av_id TEXT NOT NULL, worker_id TEXT NOT NULL, input_path TEXT NOT NULL,
                    output_path TEXT NOT NULL, target_codec TEXT NOT NULL, error_code TEXT NOT NULL,
                    finished_at REAL NOT NULL, output_sha256 TEXT NOT NULL, kept_stamp TEXT NOT NULL,
                    kept_at REAL NOT NULL, UNIQUE(task_id, job_id, output_path)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_review_path ON unconfirmed_products(output_path)")
            # Import pre-upgrade failures before a retry or deletion can hide them.
            for row in conn.execute("SELECT * FROM postprocess_tasks WHERE status='failed' AND output_path != ''"):
                _record_product(conn, row_to_task(row))
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_versions_av_status ON media_versions(av_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_postprocess_tasks_status ON postprocess_tasks(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_postprocess_tasks_av ON postprocess_tasks(av_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_postprocess_tasks_hash ON postprocess_tasks(torrent_hash)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_qb_torrents_task ON qb_torrents(task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_qb_torrents_av ON qb_torrents(av_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, created_at)")

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        for table, columns in POSTPROCESS_TABLE_COLUMNS.items():
            existing = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for column, definition in columns.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def product_path_reserved(self, path: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM unconfirmed_products WHERE output_path=? LIMIT 1", (path,)).fetchone() is not None

    def review_products(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            query = "SELECT * FROM unconfirmed_products"
            if task_id is not None:
                return [dict(row) for row in conn.execute(query + " WHERE task_id=?", (task_id,))]
            return [dict(row) for row in conn.execute(query + " ORDER BY finished_at DESC")]

    def keep_product(self, record: dict[str, Any], stamp: str) -> bool:
        with self._connect() as conn:
            result = conn.execute(
                "UPDATE unconfirmed_products SET kept_stamp=?, kept_at=? WHERE artifact_id=? AND kept_stamp=? AND kept_at=?",
                (stamp, time.time(), record["artifact_id"], record["kept_stamp"], record["kept_at"]),
            )
            return result.rowcount == 1

    def get_settings(self) -> dict[str, Any]:
        settings = json.loads(json.dumps(DEFAULT_POSTPROCESS_SETTINGS, ensure_ascii=False))
        with self._connect() as conn:
            for row in conn.execute("SELECT key, value FROM postprocess_settings"):
                try:
                    settings[row["key"]] = json.loads(row["value"])
                except json.JSONDecodeError:
                    settings[row["key"]] = row["value"]
        return normalize_postprocess_settings(settings)

    def set_automation_since(self, since: int | None) -> None:
        """Offline operator setting. Never accept a cutover in a normal settings request."""
        if since is not None:
            automation_since({"automation_since": since})
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            polling = conn.execute("SELECT value FROM subscription_settings WHERE key='poll_enabled'").fetchone()
            auto = conn.execute("SELECT value FROM postprocess_settings WHERE key='worker_auto_run'").fetchone()
            if (not polling or json.loads(polling[0]) is not False
                    or (auto and json.loads(auto[0]) is not False) or _worker_count(conn)):
                raise ValueError("请先暂停轮询和自动派发，等待在途任务结束")
            if since is None:
                conn.execute("DELETE FROM postprocess_settings WHERE key='automation_since'")
            else:
                conn.execute("INSERT OR REPLACE INTO postprocess_settings (key, value, updated_at) "
                             "VALUES ('automation_since', ?, ?)", (json.dumps(since), time.time()))

    @staticmethod
    def _automation_since(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM postprocess_settings WHERE key='automation_since'").fetchone()
        return automation_since({"automation_since": json.loads(row[0])}) if row else 0

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        for key in DEFAULT_POSTPROCESS_SETTINGS:
            if key in payload:
                current[key] = payload[key]
        current = normalize_postprocess_settings(current)
        now = time.time()
        with self._connect() as conn:
            for key, value in current.items():
                if key == "automation_since":
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO postprocess_settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, json.dumps(value, ensure_ascii=False), now),
                )
        return current

    def next_manual_run(self):
        # Any subsequent task write invalidates this one-shot request, including a pause.
        with self._connect() as conn:
            row = conn.execute("""SELECT id, updated_at FROM postprocess_tasks
                WHERE status IN ('waiting_worker','ready_to_run')
                  AND json_extract(data_json,'$.batch_run_at') = updated_at
                ORDER BY updated_at, id LIMIT 1""").fetchone()
            return tuple(row) if row else None

    def history_audits(self):
        from .subscriptions.history_audit import saved
        return saved(self)

    def history_reservations(self) -> tuple[set[str], dict[str, set[str]]]:
        """Read paths and statuses once per review, without fetching task payloads."""
        states: dict[str, set[str]] = {}
        with self._connect() as conn:
            paths = {r[0] for r in conn.execute("SELECT path FROM media_versions") if r[0]}
            for av, state, *files in conn.execute(
                "SELECT av_id, status, input_path, output_path, supersede_path FROM postprocess_tasks"
            ):
                paths.update(p for p in files if p)
                if key := canonical_av_id(av):
                    states.setdefault(key, set()).add(state)
        return paths, states

    def library_lineage(self, numbers, *, include_trashed=False):
        """Read all relevant editions and qB bindings in one snapshot, without a UI page limit."""
        versions, bindings = [], {}
        numbers = sorted(set(numbers))
        with self._connect() as conn:
            conn.execute("BEGIN")
            for offset in range(0, len(numbers), 400):
                batch = numbers[offset:offset + 400]
                params = ",".join("?" for _ in batch)
                states = "'active','superseded','trashed'" if include_trashed else "'active','superseded'"
                versions.extend(row_to_version(row) for row in conn.execute(
                    f"SELECT * FROM media_versions WHERE av_id IN ({params}) AND status IN ({states})",
                    batch))
                for row in conn.execute(
                        f"SELECT torrent_hash, task_id, av_id FROM qb_torrents WHERE av_id IN ({params})", batch):
                    bindings[row["torrent_hash"]] = (row["task_id"], row["av_id"])
        return versions, bindings

    def active_version(self, av_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_versions WHERE av_id = ? AND status = 'active' ORDER BY activated_at DESC LIMIT 1",
                (av_id,),
            ).fetchone()
        return row_to_version(row) if row else None

    def list_versions(self, av_id: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if av_id:
            where = "WHERE av_id = ?"
            params.append(av_id)
        params.append(max(1, min(500, int(limit or 100))))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM media_versions {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [row_to_version(row) for row in rows]

    def create_task(
        self,
        *,
        av_id: str,
        task_type: str,
        status: str = "created",
        source_version_id: str = "",
        supersede_version_id: str = "",
        supersede_path: str = "",
        target_codec: str = "",
        needs_subtitle: bool = False,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        task_id = uuid.uuid4().hex
        payload = {
            "id": task_id,
            "av_id": av_id,
            "task_type": task_type,
            "status": status,
            "source_version_id": source_version_id,
            "supersede_version_id": supersede_version_id,
            "supersede_path": supersede_path,
            "torrent_hash": "",
            "input_path": "",
            "output_path": "",
            "target_codec": target_codec,
            "needs_subtitle": bool(needs_subtitle),
            "error_code": "",
            "error_message": "",
            "data": data or {},
            "created_at": now,
            "updated_at": now,
            "finished_at": 0.0,
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO postprocess_tasks (
                    id, av_id, task_type, status, source_version_id, supersede_version_id, supersede_path,
                    torrent_hash, input_path, output_path, target_codec, needs_subtitle, error_code,
                    error_message, data_json, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["id"], payload["av_id"], payload["task_type"], payload["status"],
                    payload["source_version_id"], payload["supersede_version_id"], payload["supersede_path"],
                    payload["torrent_hash"], payload["input_path"], payload["output_path"], payload["target_codec"],
                    1 if payload["needs_subtitle"] else 0, payload["error_code"], payload["error_message"],
                    json.dumps(payload["data"], ensure_ascii=False), payload["created_at"], payload["updated_at"],
                    payload["finished_at"],
                ),
            )
        self.add_event(task_id, "info", "task_created", "后处理任务已创建", {"av_id": av_id, "task_type": task_type})
        return self.get_task(task_id) or payload

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM postprocess_tasks WHERE id = ?", (task_id,)).fetchone()
        return row_to_task(row) if row else None

    def task_statuses(self, task_ids: list[str]) -> dict[str, str]:
        """Batch status only. Do not deserialize the large Worker payloads while scheduling."""
        states = {}
        with self._connect() as conn:
            for i in range(0, len(task_ids), 400):
                ids = task_ids[i:i+400]
                marks = ",".join("?" for _ in ids)
                states.update(conn.execute(f"SELECT id, status FROM postprocess_tasks WHERE id IN ({marks})", ids))
        return states

    def tasks_by_id(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            result = {}
            for i in range(0, len(task_ids), 400):
                ids = task_ids[i:i+400]
                marks = ",".join("?" for _ in ids)
                rows = conn.execute(f"SELECT * FROM postprocess_tasks WHERE id IN ({marks})", ids)
                result.update((row["id"], row_to_task(row)) for row in rows)
        return result

    def list_tasks(
        self,
        *,
        limit: int | None = 100,
        offset: int = 0,
        statuses: list[str] | None = None,
        order: str = "desc",
        automatic_only: bool = False,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where = f"WHERE status IN ({placeholders})"
            params.extend(statuses)
        direction = "ASC" if str(order or "").lower() == "asc" else "DESC"
        with self._connect() as conn:
            if automatic_only and (since := self._automation_since(conn)):
                where += (" AND " if where else "WHERE ") + """(
                    (created_at >= ? AND typeof(created_at) IN ('integer','real'))
                    OR (CASE WHEN json_valid(data_json) THEN
                         json_type(data_json, '$.queue_resumed_at') IN ('integer','real')
                         AND json_extract(data_json, '$.queue_resumed_at') >= ?
                         AND json_extract(data_json, '$.queue_resumed_at') < 9223372036854775808.0
                        ELSE 0 END)
                )"""
                params.extend((since, since))
            pagination = ""
            if limit is not None:
                pagination = "LIMIT ? OFFSET ?"
                params.extend((max(1, min(500, int(limit or 100))), max(0, int(offset or 0))))
            rows = conn.execute(
                f"SELECT * FROM postprocess_tasks {where} ORDER BY created_at {direction} {pagination}",
                params,
            ).fetchall()
        return [row_to_task(row) for row in rows]

    def tasks_for_av(self, av_id: str) -> list[dict[str, Any]]:
        # Unnumbered legacy rows are candidates, never blanket reservations.
        # Resolve their filename or download metadata before returning an owner.
        target = canonical_av_id(av_id)
        if not target:
            return []
        with self._connect() as conn:
            conn.create_function("canonical_av_id", 1, canonical_av_id)
            rows = conn.execute(
                "SELECT * FROM postprocess_tasks WHERE canonical_av_id(av_id) IN (?, '')",
                (target,),
            ).fetchall()
        return [task for row in rows if inferred_record_av_id(task := row_to_task(row)) == target]

    def find_latest_task(self, av_id: str, task_type: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM postprocess_tasks WHERE av_id = ? AND task_type = ? ORDER BY created_at DESC LIMIT 1",
                (av_id, task_type),
            ).fetchone()
        return row_to_task(row) if row else None

    def find_active_task(self, av_id: str, task_type: str) -> dict[str, Any] | None:
        terminal = sorted(TERMINAL_TASK_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM postprocess_tasks
                WHERE av_id = ? AND task_type = ? AND status NOT IN ({placeholders})
                ORDER BY created_at DESC LIMIT 1
                """,
                (av_id, task_type, *terminal),
            ).fetchone()
        return row_to_task(row) if row else None

    def ensure_task(
        self,
        *,
        av_id: str,
        task_type: str,
        status: str,
        target_codec: str = "",
        needs_subtitle: bool = False,
        data: dict[str, Any] | None = None,
        reusable_error_codes: set[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        terminal = sorted(TERMINAL_TASK_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        with self._task_lock:
            with self._connect() as conn:
                row = conn.execute(
                    f"""
                    SELECT * FROM postprocess_tasks
                    WHERE av_id = ? AND task_type = ? AND status NOT IN ({placeholders})
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (av_id, task_type, *terminal),
                ).fetchone()
                if not row and reusable_error_codes:
                    codes = sorted(reusable_error_codes)
                    code_placeholders = ",".join("?" for _ in codes)
                    row = conn.execute(
                        f"""
                        SELECT * FROM postprocess_tasks
                        WHERE av_id = ? AND task_type = ? AND error_code IN ({code_placeholders})
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (av_id, task_type, *codes),
                    ).fetchone()
            if row:
                task = row_to_task(row)
                if str(task.get("status") or "") in TERMINAL_TASK_STATUSES:
                    task = self.update_task(
                        str(task["id"]),
                        status=status,
                        torrent_hash="",
                        input_path="",
                        output_path="",
                        error_code="",
                        error_message="",
                        data=data or {},
                    ) or task
                return task, False
            return self.create_task(
                av_id=av_id,
                task_type=task_type,
                status=status,
                target_codec=target_codec,
                needs_subtitle=needs_subtitle,
                data=data,
            ), True

    def dispatch_conflicts(self, *, retry_id: str = "", include_retries: bool = False) -> set[str]:
        with self._connect() as conn:
            return _dispatch_conflicts(conn, retry_id, include_retries=include_retries)

    def update_task(
        self, task_id: str, *, expected_status: str | None = None,
        expected_updated_at: float | None = None, worker_limit: int | None = None,
        guard_dispatch: bool = False, overlap_subtitles: bool = False, **fields: Any,
    ) -> dict[str, Any] | None:
        allowed = {
            "status", "source_version_id", "supersede_version_id", "supersede_path", "torrent_hash",
            "input_path", "output_path", "target_codec", "needs_subtitle", "error_code", "error_message",
            "data",
        }
        updates: dict[str, Any] = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_task(task_id)
        current = self.get_task(task_id)
        if not current:
            return None
        now = time.time()
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in updates.items():
            column = "data_json" if key == "data" else key
            assignments.append(f"{column} = ?")
            if key == "data":
                merged = dict(current.get("data") or {})
                if isinstance(value, dict):
                    merged.update(value)
                params.append(json.dumps(merged, ensure_ascii=False))
            elif key == "needs_subtitle":
                params.append(1 if value else 0)
            else:
                params.append(value)
        assignments.append("updated_at = ?")
        params.append(now)
        if updates.get("status") in TERMINAL_TASK_STATUSES:
            assignments.append("finished_at = ?")
            params.append(now)
        elif "status" in updates:
            assignments.append("finished_at = ?")
            params.append(0.0)
        where_params: list[Any] = [task_id]
        where = "id = ?"
        if expected_status is not None:
            where += " AND status = ?"
            where_params.append(expected_status)
        if expected_updated_at is not None:
            where += " AND updated_at = ?"
            where_params.append(expected_updated_at)
        with self._connect() as conn:
            if guard_dispatch or worker_limit is not None:
                # Recheck peers and capacity in the same transaction as the claim.
                conn.execute("BEGIN IMMEDIATE")
            if guard_dispatch:
                if not task_in_automation_window(current, self._automation_since(conn)):
                    return None
                if task_id in _dispatch_conflicts(conn):
                    return None
            if worker_limit is not None:
                # A competing request may have claimed this very task. Check
                # the guarded row under the write lock before counting slots.
                if guard_dispatch and not conn.execute(
                    f"SELECT 1 FROM postprocess_tasks WHERE {where}", where_params
                ).fetchone():
                    return None
                may_encode = (guard_dispatch and updates.get("status") == "dispatching"
                              and not current["data"].get("pending_subtitle_for")
                              and not current["data"].get("queue_subtitle_target"))
                _check_worker_capacity(conn, worker_limit, overlap_subtitles=overlap_subtitles and may_encode)
            cursor = conn.execute(f"UPDATE postprocess_tasks SET {', '.join(assignments)} WHERE {where}", params + where_params)
            if cursor.rowcount != 1:
                return None
            if updates.get("error_code", current["error_code"]) in REVIEW_CODES | INTERRUPTED_CODES:
                row = conn.execute("SELECT * FROM postprocess_tasks WHERE id=?", (task_id,)).fetchone()
                if row["status"] in {"failed", "completed"}:
                    _record_product(conn, row_to_task(row))
        return self.get_task(task_id)

    @contextmanager
    def subtitle_repair_state(
        self, task_id: str, *, worker_limit: int | None = None,
    ) -> Iterator[tuple[dict[str, Any] | None, dict[str, Any] | None]]:
        """Serialize repair transitions with cancellation and media version changes.

        Only task state and the active version's subtitle flag are writable here.
        Do network calls, validation and copying before acquiring this transaction.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM postprocess_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                yield None, None
                return
            task = row_to_task(row)
            if worker_limit is not None:
                _check_worker_capacity(conn, worker_limit)
            active = conn.execute(
                "SELECT * FROM media_versions WHERE av_id = ? AND status = 'active' ORDER BY activated_at DESC LIMIT 1",
                (task["av_id"],),
            ).fetchone()
            version = row_to_version(active) if active else None
            yield task, version
            if task != row_to_task(row):
                now = time.time()
                task["updated_at"] = now
                task["finished_at"] = now if task["status"] in TERMINAL_TASK_STATUSES else 0.0
                conn.execute(
                    """UPDATE postprocess_tasks SET status=?, error_code=?, error_message=?,
                       data_json=?, updated_at=?, finished_at=? WHERE id=?""",
                    (task["status"], task["error_code"], task["error_message"],
                     json.dumps(task["data"], ensure_ascii=False), now, task["finished_at"], task_id),
                )
            if version and version["has_chinese_subtitle"] and not active["has_chinese_subtitle"]:
                conn.execute("UPDATE media_versions SET has_chinese_subtitle=1 WHERE id=?", (active["id"],))

    def active_worker_count(self) -> int:
        with self._connect() as conn:
            return _worker_count(conn)

    def has_resumed_subtitle(self) -> bool:
        with self._connect() as conn:
            return _has_resumed_subtitle(conn)

    def claim_task_status(self, task_id: str, expected_statuses: list[str] | set[str] | tuple[str, ...], next_status: str) -> dict[str, Any] | None:
        statuses = [str(item) for item in expected_statuses if str(item or "").strip()]
        if not statuses:
            return None
        placeholders = ",".join("?" for _ in statuses)
        now = time.time()
        with self._connect() as conn:
            if TERMINAL_TASK_STATUSES.intersection(statuses) and next_status not in TERMINAL_TASK_STATUSES:
                conn.execute("BEGIN IMMEDIATE")
                if task_id in _dispatch_conflicts(conn, task_id):
                    return None
            cursor = conn.execute(
                f"""
                UPDATE postprocess_tasks
                SET status = ?, error_code = '', error_message = '', updated_at = ?, finished_at = 0
                WHERE id = ? AND status IN ({placeholders})
                """,
                [next_status, now, task_id, *statuses],
            )
            if cursor.rowcount != 1:
                return None
        return self.get_task(task_id)

    def delete_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM postprocess_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or row["status"] not in TERMINAL_TASK_STATUSES:
                return None
            current = row_to_task(row)
            conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM qb_torrents WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM postprocess_tasks WHERE id = ?", (task_id,))
        return current

    def bind_qb_torrent(
        self,
        *,
        task_id: str,
        av_id: str,
        torrent_hash: str,
        category: str,
        tags: str,
        save_path: str,
        status: str = "torrent_pushed",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not torrent_hash:
            return None
        now = time.time()
        with self._connect() as conn:
            if category == "moviemuse-new":
                conn.execute("BEGIN IMMEDIATE")
                bound = conn.execute("SELECT * FROM qb_torrents WHERE torrent_hash=?", (torrent_hash,)).fetchone()
                expected = (task_id,av_id,category,tags,save_path)
                if bound and tuple(bound[k] for k in ("task_id","av_id","category","tags","save_path")) != expected:
                    raise ValueError("拒绝重绑旧任务")
            conn.execute(
                """
                INSERT OR REPLACE INTO qb_torrents (
                    torrent_hash, task_id, av_id, category, tags, save_path, content_path,
                    status, progress, size, state, data_json, created_at, completed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, COALESCE((SELECT content_path FROM qb_torrents WHERE torrent_hash = ?), ''),
                    ?, COALESCE((SELECT progress FROM qb_torrents WHERE torrent_hash = ?), 0),
                    COALESCE((SELECT size FROM qb_torrents WHERE torrent_hash = ?), 0),
                    COALESCE((SELECT state FROM qb_torrents WHERE torrent_hash = ?), ''),
                    ?, COALESCE((SELECT created_at FROM qb_torrents WHERE torrent_hash = ?), ?),
                    COALESCE((SELECT completed_at FROM qb_torrents WHERE torrent_hash = ?), 0), ?)
                """,
                (
                    torrent_hash, task_id, av_id, category, tags, save_path, torrent_hash,
                    status, torrent_hash, torrent_hash, torrent_hash, json.dumps(data or {}, ensure_ascii=False),
                    torrent_hash, now, torrent_hash, now,
                ),
            )
        self.update_task(task_id, torrent_hash=torrent_hash, status=status)
        self.add_event(task_id, "info", "qb_torrent_bound", "qB 种子已绑定到系统任务", {
            "torrent_hash": torrent_hash,
            "category": category,
            "tags": tags,
            "save_path": save_path,
        })
        return self.get_qb_torrent(torrent_hash)

    def get_qb_torrent(self, torrent_hash: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM qb_torrents WHERE torrent_hash = ?", (torrent_hash,)).fetchone()
        return row_to_qb_torrent(row) if row else None

    def list_qb_torrents(self, *, statuses: list[str] | None = None, limit: int = 200,
                         automatic_only: bool = False) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where = f"WHERE status IN ({placeholders})"
            params.extend(statuses)
        with self._connect() as conn:
            if automatic_only and (since := self._automation_since(conn)):
                where += (" AND " if where else "WHERE ") + """
                    created_at >= ? AND typeof(created_at) IN ('integer','real')
                    AND EXISTS (SELECT 1 FROM postprocess_tasks t WHERE t.id=qb_torrents.task_id
                        AND t.created_at >= ? AND typeof(t.created_at) IN ('integer','real'))"""
                params.extend((since, since))
            params.append(max(1, min(1000, int(limit or 200))))
            rows = conn.execute(
                f"SELECT * FROM qb_torrents {where} ORDER BY created_at ASC LIMIT ?",
                params,
            ).fetchall()
        return [row_to_qb_torrent(row) for row in rows]

    def update_qb_torrent(self, torrent_hash: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"category", "tags", "save_path", "content_path", "status", "progress", "size", "state", "completed_at", "data"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_qb_torrent(torrent_hash)
        current = self.get_qb_torrent(torrent_hash)
        if not current:
            return None
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in updates.items():
            column = "data_json" if key == "data" else key
            assignments.append(f"{column} = ?")
            if key == "data":
                merged = dict(current.get("data") or {})
                if isinstance(value, dict):
                    merged.update(value)
                params.append(json.dumps(merged, ensure_ascii=False))
            else:
                params.append(value)
        assignments.append("updated_at = ?")
        params.append(time.time())
        params.append(torrent_hash)
        with self._connect() as conn:
            conn.execute(f"UPDATE qb_torrents SET {', '.join(assignments)} WHERE torrent_hash = ?", params)
        return self.get_qb_torrent(torrent_hash)

    def add_version(
        self,
        *,
        av_id: str,
        path: str,
        source_type: str,
        codec: str = "",
        has_chinese_subtitle: bool = False,
        status: str = "ready",
        generated_by: str = "moviemuse",
        file_size: int = 0,
        file_hash: str = "",
        mtime: float = 0,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        version_id = uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_versions (
                    id, av_id, path, source_type, codec, has_chinese_subtitle, status, generated_by,
                    file_size, file_hash, mtime, metadata_json, created_at, activated_at, trashed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id, av_id, path, source_type, codec, 1 if has_chinese_subtitle else 0, status,
                    generated_by, int(file_size or 0), file_hash, float(mtime or 0),
                    json.dumps(metadata or {}, ensure_ascii=False), now, now if status == "active" else 0, 0,
                ),
            )
        return self.get_version(version_id) or {"id": version_id, "av_id": av_id, "path": path, "status": status}

    def queue_missing_subtitles(
        self, task_id: str, *, video: Path, identity: dict[str, int], duration: float, jellyfin_item: str,
    ) -> dict[str, Any]:
        """Attach a verified AV1 library copy to one resumed download without re-encoding it."""
        if not jellyfin_item or not math.isfinite(duration) or duration <= 0 or video.resolve() != video:
            raise ValueError("已有成品的核验信息不完整")
        version_id = uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM postprocess_tasks WHERE id=?", (task_id,)).fetchone()
            task = row_to_task(row) if row else None
            if (not task or task["status"] != "ready_to_run" or not queue_resume_time(task)
                    or not task_in_automation_window(task, self._automation_since(conn))
                    or task["task_type"] not in {"subscription", "external_qb"}
                    or task["output_path"] or task["supersede_version_id"] or task_id in _dispatch_conflicts(conn)):
                raise ValueError("仅可为已恢复且尚未处理的单个下载任务补字幕")
            data = task["data"]
            if (file_identity(video) != identity or video.samefile(task["input_path"])
                    or file_identity(Path(task["input_path"])) != data.get("resume_input")
                    or any(os.path.lexists(video.with_suffix(ext)) for ext in (".zh-CN.srt", ".zh-CN.vtt"))):
                raise ValueError("原文件、成品或字幕状态已变化")
            if conn.execute(
                "SELECT 1 FROM media_versions WHERE (av_id=? AND status='active') OR path=?",
                (task["av_id"], str(video)),
            ).fetchone():
                raise ValueError("已有登记的成品，请核对版本")
            now = time.time()
            conn.execute(
                """INSERT INTO media_versions
                   (id,av_id,path,source_type,codec,has_chinese_subtitle,status,generated_by,file_size,file_hash,
                    mtime,metadata_json,created_at,activated_at,trashed_at)
                   VALUES (?,?,?,?,'av1',0,'active','existing',?,'',?,?,?,?,0)""",
                (version_id, task["av_id"], str(video), task["task_type"], identity["size"],
                 identity["mtime_ns"] / 1e9, json.dumps({"task_id": task_id, "jellyfin_item": jellyfin_item}), now, now),
            )
            data.update(
                version_id=version_id,
                queue_subtitle_target={"version_id": version_id, "path": str(video), "identity": identity},
                transcode_validation={"reused": True, "duration": duration, "file_size": identity["size"]},
                source_trash={"status": "skipped"}, jellyfin_refresh={"status": "skipped"},
            )
            conn.execute(
                """UPDATE postprocess_tasks SET output_path=?, needs_subtitle=1, data_json=?, updated_at=?
                   WHERE id=?""", (str(video), json.dumps(data, ensure_ascii=False), now, task_id),
            )
        self.add_event(task_id, "info", "queue_subtitle_target", "已核对媒体库中的 AV1 成品，保留原视频，仅补中文字幕")
        return self.get_task(task_id)

    def get_version(self, version_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM media_versions WHERE id = ?", (version_id,)).fetchone()
        return row_to_version(row) if row else None

    def update_version(self, version_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "path", "source_type", "codec", "has_chinese_subtitle", "status", "generated_by",
            "file_size", "file_hash", "mtime", "metadata", "activated_at", "trashed_at",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_version(version_id)
        current = self.get_version(version_id)
        if not current:
            return None
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in updates.items():
            column = "metadata_json" if key == "metadata" else key
            assignments.append(f"{column} = ?")
            if key == "metadata":
                merged = dict(current.get("metadata") or {})
                if isinstance(value, dict):
                    merged.update(value)
                params.append(json.dumps(merged, ensure_ascii=False))
            elif key == "has_chinese_subtitle":
                params.append(1 if value else 0)
            else:
                params.append(value)
        params.append(version_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE media_versions SET {', '.join(assignments)} WHERE id = ?", params)
        return self.get_version(version_id)

    def confirm_standard_upgrade(self, *, task_id, previous_id, version_id, path, retained, metadata):
        """Compare-and-set both paths after verifying Jellyfin. A replay only confirms the same pair."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute("SELECT * FROM postprocess_tasks WHERE id=?", (task_id,)).fetchone()
            old = conn.execute("SELECT * FROM media_versions WHERE id=?", (previous_id,)).fetchone()
            new = conn.execute("SELECT * FROM media_versions WHERE id=?", (version_id,)).fetchone()
            if not task or not old or not new or previous_id == version_id:
                return False
            data, prior, future = row_json(task,"data_json"), row_json(old,"metadata_json"), row_json(new,"metadata_json")
            if (task["task_type"] != "standard_upgrade" or task["status"] != "completed" or task["error_code"]
                    or data.get("version_id") != version_id or task["source_version_id"] != previous_id
                    or old["av_id"] != new["av_id"] or task["av_id"] != new["av_id"]
                    or future.get("task_id") != task_id or not new["has_chinese_subtitle"]
                    or future.get("output_sha256") != metadata["verified_decode"]["output_sha256"]):
                return False
            active = conn.execute("SELECT id FROM media_versions WHERE av_id=? AND status='active'",
                                  (new["av_id"],)).fetchall()
            if len(active) != 1:
                return False
            if active[0]["id"] == version_id:
                return (old["status"] == "superseded" and old["path"] == retained["video"]
                        and new["path"] == path and future.get("previous_id") == previous_id)
            if (active[0]["id"] != previous_id or old["path"] != path or new["status"] != "ready"
                    or new["path"] != task["output_path"]):
                return False
            prior.update(retained_subtitle=retained["caption"], successor=version_id)
            manual = (data.get("upgrade") or {}).get("manual") or {}
            if manual:
                original = manual.get("previous") or {}
                if (manual.get("candidate_only") or manual.get("av") != old["av_id"]
                        or original.get("torrent_hash") != data["upgrade"].get("hash")):
                    return False
                # Only persist the reconstructed profile together with the verified switch.
                if not prior.get("release_profile"):
                    prior["release_profile"] = original
            future.update(metadata,previous_id=previous_id,activated_by="standard_upgrade")
            conn.execute("UPDATE media_versions SET status='superseded',path=?,metadata_json=? WHERE id=?",
                         (retained["video"],json.dumps(prior,ensure_ascii=False),previous_id))
            conn.execute("UPDATE media_versions SET status='active',path=?,metadata_json=?,activated_at=? WHERE id=?",
                         (path,json.dumps(future,ensure_ascii=False),time.time(),version_id))
            data["activation"] = dict(status="activated",active_version_id=version_id)
            conn.execute("UPDATE postprocess_tasks SET data_json=?,updated_at=? WHERE id=?",
                         (json.dumps(data,ensure_ascii=False),time.time(),task_id))
            return True

    def activate_version(
        self,
        version_id: str,
        *,
        supersede_version_id: str = "",
        trashed_path: str = "",
        trash_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            new_row = conn.execute("SELECT * FROM media_versions WHERE id = ?", (version_id,)).fetchone()
            if not new_row:
                return {"status": "missing", "message": "新版本不存在"}
            av_id = str(new_row["av_id"] or "")
            active_row = conn.execute(
                "SELECT * FROM media_versions WHERE av_id = ? AND status = 'active' ORDER BY activated_at DESC LIMIT 1",
                (av_id,),
            ).fetchone()
            if supersede_version_id:
                if not active_row:
                    return {"status": "conflict", "message": "创建洗版时绑定了旧版本，但当前没有 active version"}
                if str(active_row["id"]) != supersede_version_id:
                    return {
                        "status": "conflict",
                        "message": "active version 已变化，拒绝替换旧版本",
                        "current_active_version_id": str(active_row["id"]),
                        "expected_active_version_id": supersede_version_id,
                    }
            elif active_row and str(active_row["id"]) != version_id:
                return {
                    "status": "conflict",
                    "message": "当前已存在 active version，未绑定 supersede_version_id，拒绝覆盖",
                    "current_active_version_id": str(active_row["id"]),
                    "new_version_id": version_id,
                }
            metadata = row_json(new_row, "metadata_json")
            metadata["activated_by"] = "postprocess"
            if trash_result:
                metadata["trash_result"] = trash_result
            conn.execute(
                "UPDATE media_versions SET status = 'superseded' WHERE av_id = ? AND status = 'active'",
                (av_id,),
            )
            conn.execute(
                "UPDATE media_versions SET status = 'active', activated_at = ?, metadata_json = ? WHERE id = ?",
                (now, json.dumps(metadata, ensure_ascii=False), version_id),
            )
            if supersede_version_id and trashed_path:
                old_metadata = row_json(active_row, "metadata_json") if active_row else {}
                old_metadata["trashed_path"] = trashed_path
                if trash_result:
                    old_metadata["trash_result"] = trash_result
                conn.execute(
                    "UPDATE media_versions SET status = 'trashed', trashed_at = ?, metadata_json = ? WHERE id = ?",
                    (now, json.dumps(old_metadata, ensure_ascii=False), supersede_version_id),
                )
        return {"status": "activated", "version": self.get_version(version_id), "active_version_id": version_id}

    def add_event(self, task_id: str, level: str, stage: str, message: str, data: dict[str, Any] | None = None) -> None:
        now = time.time()
        payload = data or {}
        with self._event_lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO task_events (task_id, level, stage, message, data_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (task_id, level, stage, message, json.dumps(payload, ensure_ascii=False), now),
                )
            self._record_event_write()
        self._mirror_event_to_system_log(task_id, level, stage, message, payload, now)

    def add_event_if_due(
        self,
        task_id: str,
        level: str,
        stage: str,
        message: str,
        data: dict[str, Any] | None = None,
        *,
        min_interval_seconds: float,
        fingerprint: str = "",
    ) -> bool:
        """Insert an event only when its state changed or its heartbeat is due."""
        now = time.time()
        payload = dict(data or {})
        if fingerprint:
            payload["fingerprint"] = fingerprint
        with self._event_lock:
            with self._connect() as conn:
                previous = conn.execute(
                    """
                    SELECT data_json, created_at
                    FROM task_events
                    WHERE task_id = ? AND stage = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (task_id, stage),
                ).fetchone()
                if previous:
                    previous_payload: dict[str, Any] = {}
                    try:
                        parsed = json.loads(previous["data_json"] or "{}")
                        if isinstance(parsed, dict):
                            previous_payload = parsed
                    except Exception:
                        previous_payload = {}
                    same_fingerprint = not fingerprint or previous_payload.get("fingerprint") == fingerprint
                    if same_fingerprint and now - float(previous["created_at"] or 0) < max(0.0, min_interval_seconds):
                        return False
                conn.execute(
                    "INSERT INTO task_events (task_id, level, stage, message, data_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (task_id, level, stage, message, json.dumps(payload, ensure_ascii=False), now),
                )
            self._record_event_write()
        self._mirror_event_to_system_log(task_id, level, stage, message, payload, now)
        return True

    def _record_event_write(self) -> None:
        self._event_write_count += 1
        if self._event_write_count % 250 == 0:
            self.prune_events()

    def prune_events(self) -> dict[str, int]:
        retention_days = max(1, int(os.getenv("TASK_EVENT_RETENTION_DAYS", "30")))
        max_rows = max(1, int(os.getenv("TASK_EVENT_MAX_ROWS", "50000")))
        cutoff = time.time() - retention_days * 86400
        with self._connect() as conn:
            expired = conn.execute("DELETE FROM task_events WHERE created_at < ?", (cutoff,)).rowcount
            overflow = conn.execute(
                """
                DELETE FROM task_events
                WHERE id IN (
                    SELECT id FROM task_events ORDER BY id DESC LIMIT -1 OFFSET ?
                )
                """,
                (max_rows,),
            ).rowcount
        return {"expired": max(0, expired), "overflow": max(0, overflow)}

    def _mirror_event_to_system_log(
        self,
        task_id: str,
        level: str,
        stage: str,
        message: str,
        data: dict[str, Any],
        ts: float,
    ) -> None:
        entry_data = {"task_id": task_id, "stage": stage, **(data or {})}
        entry = {
            "ts": ts,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
            "level": level,
            "source": "postprocess",
            "message": message,
            "data": entry_data,
        }
        try:
            with self._log_lock:
                append_json_log(self.log_file, entry)
        except Exception:
            pass

    def list_events(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
                (task_id, max(1, min(1000, int(limit or 200)))),
            ).fetchall()
        return [row_to_event(row) for row in rows]


def normalize_postprocess_settings(raw: dict[str, Any]) -> dict[str, Any]:
    result = dict(DEFAULT_POSTPROCESS_SETTINGS)
    result.update(raw if isinstance(raw, dict) else {})
    result["auto_transcode_enabled"] = bool(result.get("auto_transcode_enabled"))
    result["auto_subtitle_enabled"] = bool(result.get("auto_subtitle_enabled"))
    result["worker_auto_run"] = bool(result.get("worker_auto_run"))
    result["external_qb_adopt_enabled"] = bool(result.get("external_qb_adopt_enabled"))
    result["external_qb_trash_source_enabled"] = bool(result.get("external_qb_trash_source_enabled"))
    result["ffmpeg_mode"] = str(result.get("ffmpeg_mode") or "").strip().lower()
    if result["ffmpeg_mode"] not in {"standard", "custom"}:
        result["ffmpeg_mode"] = "custom" if bool(result.get("ffmpeg_custom_enabled")) else "standard"
    result["ffmpeg_standard_enabled"] = result["ffmpeg_mode"] == "standard"
    result["ffmpeg_custom_enabled"] = result["ffmpeg_mode"] == "custom"
    result["target_codec"] = str(result.get("target_codec") or "av1").lower()
    if result["target_codec"] not in {"h265", "av1"}:
        result["target_codec"] = "av1"
    for key in ("download_dir", "output_dir", "target_encoder", "preset", "preset_flag", "ffmpeg_custom_template"):
        result[key] = str(result.get(key) or DEFAULT_POSTPROCESS_SETTINGS[key]).strip()
    result["download_dir"] = normalize_container_media_path(result["download_dir"], DEFAULT_POSTPROCESS_SETTINGS["download_dir"])
    result["output_dir"] = normalize_container_media_path(result["output_dir"], DEFAULT_POSTPROCESS_SETTINGS["output_dir"])
    if result["preset_flag"] not in {"-preset", "-cpu-used"}:
        result["preset_flag"] = "-preset"
    for key, fallback, low, high in (("crf", 36, 12, 51), ("max_concurrency", 1, 1, 8)):
        try:
            number = int(result.get(key) or fallback)
        except (TypeError, ValueError):
            number = fallback
        result[key] = max(low, min(high, number))
    result["allowed_categories"] = normalize_string_list(result.get("allowed_categories"))
    result["required_tags"] = normalize_string_list(result.get("required_tags"))
    result["custom_encoding_presets"] = normalize_encoding_presets(result.get("custom_encoding_presets"))
    return result


def normalize_container_media_path(value: str, fallback: str) -> str:
    text = str(value or fallback or "").strip().replace("\\", "/")
    if not text:
        return str(fallback)
    if text.startswith("//") or re.match(r"^[A-Za-z]:/", text):
        return text
    if text.startswith("/"):
        return text.rstrip("/") or "/"
    return f"/media/{text.strip('/')}"


def normalize_encoding_presets(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    presets: list[dict[str, Any]] = []
    for item in value[:20]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        encoder = str(item.get("encoder") or "").strip()
        if not name or not encoder:
            continue
        codec = str(item.get("codec") or "av1").strip().lower()
        if codec not in {"av1", "h265"}:
            codec = "av1"
        preset_flag = str(item.get("preset_flag") or "-preset").strip()
        if preset_flag not in {"-preset", "-cpu-used"}:
            preset_flag = "-preset"
        try:
            quality = max(12, min(51, int(item.get("quality") or item.get("crf") or 36)))
        except (TypeError, ValueError):
            quality = 36
        presets.append(
            {
                "name": name,
                "codec": codec,
                "encoder": encoder,
                "preset": str(item.get("preset") or "p1").strip(),
                "preset_flag": preset_flag,
                "quality": quality,
            }
        )
    return presets


def normalize_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        parts = value.replace("\n", ",").split(",")
    elif isinstance(value, list):
        parts = value
    else:
        parts = []
    result: list[str] = []
    seen: set[str] = set()
    for item in parts:
        text = str(item or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def row_json(row: sqlite3.Row, key: str) -> dict[str, Any]:
    try:
        value = json.loads(row[key] or "{}")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "av_id": row["av_id"],
        "task_type": row["task_type"],
        "status": row["status"],
        "source_version_id": row["source_version_id"],
        "supersede_version_id": row["supersede_version_id"],
        "supersede_path": row["supersede_path"],
        "torrent_hash": row["torrent_hash"],
        "input_path": row["input_path"],
        "output_path": row["output_path"],
        "target_codec": row["target_codec"],
        "needs_subtitle": bool(row["needs_subtitle"]),
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "data": row_json(row, "data_json"),
        "created_at": float(row["created_at"] or 0),
        "updated_at": float(row["updated_at"] or 0),
        "finished_at": float(row["finished_at"] or 0),
    }


def row_to_qb_torrent(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "torrent_hash": row["torrent_hash"],
        "task_id": row["task_id"],
        "av_id": row["av_id"],
        "category": row["category"],
        "tags": row["tags"],
        "save_path": row["save_path"],
        "content_path": row["content_path"],
        "status": row["status"],
        "progress": float(row["progress"] or 0),
        "size": int(row["size"] or 0),
        "state": row["state"],
        "data": row_json(row, "data_json"),
        "created_at": float(row["created_at"] or 0),
        "completed_at": float(row["completed_at"] or 0),
        "updated_at": float(row["updated_at"] or 0),
    }


def row_to_version(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "av_id": row["av_id"],
        "path": row["path"],
        "source_type": row["source_type"],
        "codec": row["codec"],
        "has_chinese_subtitle": bool(row["has_chinese_subtitle"]),
        "status": row["status"],
        "generated_by": row["generated_by"],
        "file_size": int(row["file_size"] or 0),
        "file_hash": row["file_hash"],
        "mtime": float(row["mtime"] or 0),
        "metadata": row_json(row, "metadata_json"),
        "created_at": float(row["created_at"] or 0),
        "activated_at": float(row["activated_at"] or 0),
        "trashed_at": float(row["trashed_at"] or 0),
    }


def row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "level": row["level"],
        "stage": row["stage"],
        "message": row["message"],
        "data": row_json(row, "data_json"),
        "created_at": float(row["created_at"] or 0),
    }
