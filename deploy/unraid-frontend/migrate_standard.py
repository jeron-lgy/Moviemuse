"""Prepare a new data overlay from two stopped or consistent snapshots, never live databases."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

BINDING = ("status", "library_status", "jellyfin_item_id", "jellyfin_item_name", "jellyfin_path",
           "library_confirmed_at", "library_confirmation_source", "library_checked_at",
           "library_notification_armed", "library_notification_key", "library_notified_at",
           "download_status", "download_message")
SOURCE = ("qb_hash", "downloaded_at", "mteam_torrent_id", "mteam_torrent_title")
POST = dict(worker_auto_run=False, external_qb_adopt_enabled=False, external_qb_trash_source_enabled=False,
            auto_transcode_enabled=True, auto_subtitle_enabled=True, target_codec="av1",
            download_dir="/media/moviemuse/downloads", output_dir="/media/moviemuse/processing/transcode")


def require(value, message):
    if not value:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_bytes())


def snapshot(root):
    path = root / "subscriptions.sqlite3"
    require(path.is_file() and not path.is_symlink()
            and not any(Path(str(path) + s).exists() for s in ("-wal", "-shm", "-journal")),
            "需要完整的离线快照")
    return path


def versions(db, job):
    key, av, digest = job["task"], job["av"], job["hash"]
    row = db.execute("SELECT data_json FROM old.postprocess_tasks WHERE id=? AND av_id=? "
                     "AND torrent_hash=? AND status='completed'", (key, av, digest)).fetchone()
    require(row, "缺少完成任务")
    data = json.loads(row[0])
    record = job["record"]
    require(data["instant_play"]["owner"] == record["owner"] and record["run"] == job["run"]
            and record["hash"] == digest and data["worker_id"] == job["worker"]
            and data["worker_done"]["output_sha256"] == job["change"]["digest"], "标准库任务回执不匹配")
    vid = data["version_id"]
    version = db.execute("SELECT metadata_json FROM old.media_versions WHERE id=? AND av_id=? AND path=?",
                         (vid, av, record["path"])).fetchone()
    require(version and json.loads(version[0])["task_id"] == key, "标准库版本不匹配")
    require(db.execute("SELECT 1 FROM old.qb_torrents WHERE task_id=? AND torrent_hash=? AND av_id=?",
                       (key, digest, av)).fetchone(), "缺少 qB 绑定")
    for table, field, value in (("postprocess_tasks", "id", key), ("media_versions", "id", vid),
                                ("qb_torrents", "torrent_hash", digest)):
        require(not db.execute(f"SELECT 1 FROM main.{table} WHERE av_id=? OR {field}=?",
                               (av, value)).fetchone(), "现有任务或媒体归属冲突")
        db.execute(f"INSERT INTO main.{table} SELECT * FROM old.{table} WHERE {field}=?", (value,))
    db.execute("INSERT INTO task_events(task_id,level,stage,message,data_json,created_at) "
               "SELECT task_id,level,stage,message,data_json,created_at FROM old.task_events "
               "WHERE task_id=? ORDER BY id", (key,))


def merge(db, folder, links):
    for table in ("postprocess_tasks", "media_versions", "qb_torrents"):
        columns = lambda schema: [c[1] for c in db.execute(f"PRAGMA {schema}.table_info({table})")]
        require(columns("main") == columns("old"), "两端表结构不同")
    rows = {key: json.loads(raw) for key, raw in db.execute("SELECT id,data FROM main.subscription_av")}
    old = {key: json.loads(raw) for key, raw in db.execute("SELECT id,data FROM old.subscription_av")}
    managed = {}
    skipped = 0
    for path in sorted((folder / "resident").glob("mm*.json")):
        job = read_json(path)
        require(job["resident"] and job["standard"] and job["run"] == path.stem
                and re.fullmatch("mm(?:dev|std)-[0-9a-f]{16}", path.stem), "无效任务日志")
        if job["phase"] == "skipped" and not job.get("hash"):
            skipped += 1
            continue
        av = job["av"]
        require(job["phase"] == "done" and av in old and av not in managed, "有在途或多版本任务，需先核对")
        require(job["hash"] == old[av].get("qb_hash") and job["record"]["item"] == old[av]["jellyfin_item_id"]
                and job["record"]["path"] == old[av]["jellyfin_path"], "订阅和记录不符")
        versions(db, job)
        managed[av] = job
    require(managed, "没有可迁移的标准库任务")

    def valid(row):
        item = row.get("jellyfin_item_id")
        return bool(item and links.get(item) and links[item] == row.get("jellyfin_path"))

    review = {}
    counts = dict(managed=len(managed), skipped=skipped, rebind=0, added=0, subscriptions=len(rows.keys() | old.keys()))
    now = time.time()
    for key, incoming in old.items():
        original = rows.get(key)
        require(key == incoming["id"], "订阅编号不一致")
        if key in managed:
            require(valid(incoming) and (not original or not original.get("qb_hash")
                                         or original["qb_hash"] == incoming["qb_hash"]), "已绑定的播放条目有冲突")
        if not original:
            result = incoming
            counts["added"] += 1
        else:
            result = original.copy()
            same = all(original.get(k) == incoming.get(k) for k in ("jellyfin_item_id", "jellyfin_path"))
            if not same and valid(original) and valid(incoming):
                require(key not in managed, "受管条目存在两个有效版本")
                review[key] = {k: incoming.get(k) for k in BINDING}
                continue
            if key in managed or (valid(incoming) and not valid(original)):
                for field in BINDING + (SOURCE if key in managed else ()):
                    if field in incoming:
                        result[field] = incoming[field]
                counts["rebind"] += int(not same)
            if result == original:
                continue
        db.execute("INSERT OR REPLACE INTO main.subscription_av(id,data,updated_at) VALUES (?,?,?)",
                   (key, json.dumps(result, ensure_ascii=False), now))
    for table, settings in (("postprocess_settings", POST), ("subscription_settings", {"poll_enabled": False})):
        for key, value in settings.items():
            db.execute(f"INSERT OR REPLACE INTO {table}(key,value,updated_at) VALUES (?,?,?)",
                       (key, json.dumps(value), now))
    findings = {}
    for key, row in db.execute("SELECT id,data FROM main.subscription_av"):
        current = json.loads(row)
        if key in review or (current.get("jellyfin_item_id") and not valid(current)):
            findings[key] = dict(item=current["jellyfin_item_id"], path=current.get("jellyfin_path"),
                                 checked=current.get("library_checked_at"),
                                 reason="存在两个有效播放版本，请核对" if key in review else "迁移时未匹配原播放条目，请核对")
    counts["review"] = len(review)
    counts["unmatched"] = len(findings) - len(review)
    (folder / "migration-findings.json").write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
    (folder / "review.json").write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    return counts


def prepare(primary, previous, links, output):
    primary, previous, output = (Path(p).resolve() for p in (primary, previous, output))
    require(primary != previous and not output.exists() and primary not in output.parents
            and previous not in output.parents, "请使用新的独立输出目录")
    source, old = snapshot(primary), snapshot(previous)
    archive = previous / ".single-trial"
    require(not archive.is_symlink() and (archive / "resident").is_dir()
            and not any(p.is_symlink() for p in archive.rglob("*")), "标准库日志不完整")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "stage"
        folder = stage / ".single-trial"
        folder.mkdir(parents=True)
        shutil.copytree(archive / "resident", folder / "resident")
        shutil.copyfile(archive / "eligible.json", folder / "eligible.json")
        dbpath = stage / source.name
        shutil.copyfile(source, dbpath)
        with closing(sqlite3.connect(dbpath.as_uri(), uri=True)) as db:
            db.execute("ATTACH DATABASE ? AS old", (old.as_uri() + "?mode=ro",))
            with db:
                db.execute("BEGIN")
                counts = merge(db, folder, links)
                require(db.execute("PRAGMA main.quick_check").fetchall() == [("ok",)]
                        and not db.execute("PRAGMA main.foreign_key_check").fetchone(), "迁移后校验失败")
        stage.rename(output)
        return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("primary", "previous", "links", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    print(json.dumps(prepare(args.primary, args.previous, read_json(args.links), args.output)))
