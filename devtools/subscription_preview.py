"""Seed a NEW offline Unraid dev directory. Inputs are read-only, stopped instances."""
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from app.controller.mteam_service import DEFAULT_MTEAM_API_URL

PREFERENCES = ("actress_cron", "av_cron", "wash_cron", "postprocess_cron", "maker_cron",
               "ranking_cron", "asset_cron", "asset_cache_max_mb", "max_coactors", "wash",
               "pinned_makers", "javdb_source_enabled")
SUBSCRIPTIONS = ("subscription_av", "subscription_actress", "subscription_metadata_cache",
                 "subscription_asset_cache")


def read_db(root):
    path = root / "subscriptions.sqlite3"
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise RuntimeError("数据库仍有未合并日志，请使用已停写的干净副本")
    return path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"


def seed(old, dev, output):
    if (dev / ".subscription-preview").exists():
        raise RuntimeError("已启用订阅预览，禁止重复覆盖")
    output.mkdir(mode=0o700)
    settings = json.loads((dev / "system_settings.json").read_bytes())
    source = json.loads((old / "system_settings.json").read_bytes())
    for key in ("network", "mteam", "jellyfin"):
        settings[key] = source[key]
    if settings["mteam"].get("mode") == "api" and not settings["mteam"].get("api_url"):
        settings["mteam"]["api_url"] = DEFAULT_MTEAM_API_URL
    if any(settings.get("qbittorrent", {}).get(k) for k in ("url", "api_key", "password")):
        raise RuntimeError("开发环境已有下载器配置，停止自动导入")
    (output / "system_settings.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    for name in ("initial_admin_password.txt", "compute_settings.json", "worker-id"):
        if (dev / name).is_file():
            shutil.copyfile(dev / name, output / name)
    with closing(sqlite3.connect(read_db(dev), uri=True)) as current, closing(
        sqlite3.connect(output / "subscriptions.sqlite3", uri=True)
    ) as db:
        current.backup(db)
        db.execute("ATTACH DATABASE ? AS old", (read_db(old),))
        with db:
            for table in ("subscription_av", "media_versions", "postprocess_tasks", "qb_torrents"):
                key = "id" if table == "subscription_av" else "av_id"
                if db.execute(f"SELECT 1 FROM main.{table} WHERE {key} IS NULL OR "
                              f"({key} NOT LIKE 'DEMO-%' AND {key} NOT LIKE 'MMDEV-%') LIMIT 1").fetchone():
                    raise RuntimeError("发现非样例数据，停止自动替换")
            if db.execute("SELECT 1 FROM main.subscription_actress LIMIT 1").fetchone():
                raise RuntimeError("开发版已有演员订阅")
            for table in ("task_events", "qb_torrents", "media_versions", "postprocess_tasks"):
                db.execute(f"DELETE FROM main.{table}")
            for table in SUBSCRIPTIONS:
                fields = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")]
                if fields != [row[1] for row in db.execute(f"PRAGMA old.table_info({table})")]:
                    raise RuntimeError("订阅表结构不一致")
                db.execute(f"DELETE FROM main.{table}")
                db.execute(f"INSERT INTO main.{table} SELECT * FROM old.{table}")
            db.execute("INSERT OR REPLACE INTO main.subscription_settings SELECT * FROM old.subscription_settings "
                       "WHERE key IN (" + ",".join("?" for _ in PREFERENCES) + ")", PREFERENCES)
            for table, keys in (("subscription_settings", ("poll_enabled",)),
                                ("postprocess_settings", ("worker_auto_run", "external_qb_adopt_enabled",
                                                          "external_qb_trash_source_enabled"))):
                for key in keys:
                    if db.execute(f"UPDATE main.{table} SET value='false' WHERE key=?", (key,)).rowcount != 1:
                        raise RuntimeError("没有找到自动执行开关")
        if db.execute("PRAGMA main.quick_check").fetchall() != [("ok",)] or db.execute("PRAGMA main.foreign_key_check").fetchone():
            raise RuntimeError("订阅副本数据库校验失败")
        for folder in ("subscription-assets", "dmm-cache", "javdb-cache"):
            src = old / folder
            if src.exists():
                if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
                    raise RuntimeError("缓存中存在符号链接")
                shutil.copytree(src, output / folder, copy_function=shutil.copyfile)
        assets = output / "subscription-assets"
        missing = 0
        for path, size in db.execute("SELECT local_path, bytes FROM main.subscription_asset_cache"):
            file = (output / path).resolve()
            if not file.is_relative_to(assets.resolve()):
                raise RuntimeError("资源路径越界")
            if not file.is_file() or file.stat().st_size != size:
                missing += 1
        print({table: db.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0] for table in SUBSCRIPTIONS},
              "missing_assets", missing)
    (output / ".subscription-preview").touch(mode=0o600)


if __name__ == "__main__":
    os.umask(0o077)
    seed(Path("/old"), Path("/data"), Path("/stage/data"))
