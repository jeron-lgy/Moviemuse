"""Offline provisioning. Read-only settings and databases, new trial directory only."""
import json
import os
from contextlib import closing
from pathlib import Path
import re
import secrets
import sqlite3

from app.controller.catalog import canonical_av_id
from devtools.unraid_hosts import configure_trial


def prepare():
    configure_trial()
    from app.controller.subscriptions.trial import QB

    os.umask(0o077)
    data = Path("/data")
    target = Path("/trial")
    if not (data / ".subscription-preview").is_file() or any(target.iterdir()):
        raise RuntimeError("开发副本未就绪，或已有实测")
    worker = os.environ["TRIAL_WORKER"]
    if not re.fullmatch(r"[a-f0-9]{32}", worker):
        raise RuntimeError("Worker 身份异常")
    if any(Path("/old/subscriptions.sqlite3" + suffix).exists() for suffix in ("-wal", "-journal")):
        raise RuntimeError("需要已停止的正式库")
    with closing(sqlite3.connect("file:/old/subscriptions.sqlite3?mode=ro&immutable=1", uri=True)) as db:
        excluded = {canonical_av_id(row[0]) for row in db.execute(
            "SELECT id FROM subscription_av UNION SELECT av_id FROM postprocess_tasks UNION SELECT av_id FROM qb_torrents")}
        hashes = {str(row[0]).lower() for row in db.execute(
            "SELECT torrent_hash FROM qb_torrents UNION SELECT torrent_hash FROM postprocess_tasks") if row[0]}
    with closing(sqlite3.connect("file:/data/subscriptions.sqlite3?mode=ro&immutable=1", uri=True)) as db:
        for table in ("postprocess_tasks", "qb_torrents"):
            if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise RuntimeError("开发副本已有任务")
        excluded.update(canonical_av_id(row[0]) for row in db.execute("SELECT id FROM subscription_av"))
    path = data / "system_settings.json"
    settings = json.loads(path.read_bytes())
    qb = json.loads(Path("/old/system_settings.json").read_bytes())["qbittorrent"]
    if (settings["qbittorrent"].get("url") or qb["url"].rstrip("/") != QB
            or qb["save_path"] != "/media/study3" or qb["category"] != "study3" or qb["tags"] != "moviemuse"):
        raise RuntimeError("下载器设置变化，未继承")
    if not qb.get("api_key"):
        raise RuntimeError("缺少下载器 API 配置")
    with (target / "downloader.json").open("x") as f:
        json.dump({k: qb[k] for k in ("url", "category", "tags", "save_path", "api_key")}, f)
    with (target / "state.json").open("x") as f:
        json.dump(dict(phase="preparing", message="实测准备中", run="mmdev-" + secrets.token_hex(8),
                       worker=worker, excluded=sorted(excluded), excluded_hashes=sorted(hashes),
                       jellyfin_url=settings["jellyfin"]["url"], library_id=settings["jellyfin"]["library_id"]), f)
    print("准备完成，排除历史番号及哈希", len(excluded), len(hashes))


if __name__ == "__main__":
    prepare()
