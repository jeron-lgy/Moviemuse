import json
import sqlite3
from contextlib import closing


def jobs_busy(console, worker=None):
    """Defer a reload for live transcodes, callbacks, validation and subtitle jobs."""
    try:
        for directory in (console, worker):
            if directory is None:
                continue
            jobs = directory / "subtitle_jobs.json"
            if jobs.exists() and any(j["status"] in {"queued", "running", "translating", "translation_queued"}
                                     for j in json.loads(jobs.read_text(encoding="utf-8"))):
                return True
            db = directory / "transcode_jobs.sqlite3"
            if db.exists():
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.2)) as conn:
                    if any(json.loads(r[0])["status"] not in {"worker_done", "failed", "cancelled"}
                           for r in conn.execute("SELECT receipt FROM jobs")):
                        return True
        if console is None:
            return False
        db = console / "subscriptions.sqlite3"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.2)) as conn:
            return bool(conn.execute("""SELECT 1 FROM postprocess_tasks WHERE status IN (
                'dispatching','sent_to_worker','transcoding','worker_done','cancel_pending',
                'transcode_validating','transcode_done','subtitle_processing','subtitle_validating',
                'version_validating','jellyfin_refreshing') LIMIT 1""").fetchone())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return True
