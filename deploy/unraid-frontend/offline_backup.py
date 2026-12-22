"""Offline MovieMuse controller backup. No stop, restart, removal or in-place restore."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

DATABASES = ("subscriptions.sqlite3", "transcode_jobs.sqlite3", "movie_dedupe.sqlite3", "scan_cache.sqlite3")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files(root: Path) -> dict[str, str]:
    result = {}

    def visit(folder: Path) -> None:
        for path in folder.iterdir():
            info = path.lstat()
            if path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("备份目录不允许链接或重解析点")
            if stat.S_ISDIR(info.st_mode):
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                result[path.relative_to(root).as_posix()] = digest(path)
            else:
                raise ValueError("备份目录含特殊文件")
    visit(root)
    return result


def validate_databases(data: Path) -> None:
    if not (data / "subscriptions.sqlite3").is_file():
        raise ValueError("缺少控制端 subscriptions.sqlite3，请核对数据目录")
    # Opening a WAL database can change its sidecars. Validate only disposable copies.
    for name in DATABASES:
        db_path = data / name
        if not db_path.exists():
            continue
        if not db_path.stat().st_size:
            raise ValueError(f"{name} 为空")
        with tempfile.TemporaryDirectory() as temp:
            test_file = Path(temp) / name
            for suffix in ("", "-wal", "-journal"):
                source = data / (name + suffix)
                if source.exists():
                    shutil.copyfile(source, Path(temp) / source.name)
            with closing(sqlite3.connect(test_file)) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError(f"{name} 完整性校验失败")
                if name == DATABASES[0]:
                    db.execute("SELECT id FROM subscription_av LIMIT 0")
                    db.execute("SELECT key, value FROM subscription_settings LIMIT 0")


@contextmanager
def new_directory(source: Path, target: Path):
    if source.is_symlink() or target.is_symlink():
        raise ValueError("拒绝使用符号链接目录")
    source, target = source.resolve(strict=True), target.resolve()
    if not source.is_dir() or target.exists() or target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("目标必须是位于源目录之外的全新路径")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".moviemuse-", dir=target.parent) as stage:
        pending = Path(stage) / "pending"
        pending.mkdir(mode=0o700)
        yield pending
        if target.exists() or target.is_symlink():
            raise FileExistsError("目标目录已存在")
        pending.rename(target)


def inspect_stopped(container: str, data: Path) -> dict:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("容器名无效")
    result = subprocess.run(["docker", "container", "inspect", container], check=True,
                            capture_output=True, timeout=30)
    record, = json.loads(result.stdout)
    if record["State"]["Status"] not in {"exited", "created"} or record["State"].get("Running"):
        raise ValueError("请先停服并确认没有其他实例访问数据")
    mounts = [m for m in record["Mounts"] if m["Destination"] == "/data" and m["Type"] == "bind"]
    if len(mounts) != 1 or not data.samefile(mounts[0]["Source"]):
        raise ValueError("容器 /data 与指定路径不匹配")
    if not re.fullmatch("sha256:[0-9a-f]{64}", record["Image"]):
        raise ValueError("无效镜像 ID")
    return record


def create(data: Path, target: Path, *, container: str = "", compose: Path | None = None) -> None:
    record = inspect_stopped(container, data) if container else None
    with new_directory(data, target) as pending:
        original = files(data)
        shutil.copytree(data, pending / "data")
        if files(pending / "data") != original:
            raise ValueError("数据副本与源文件不一致")
        validate_databases(pending / "data")
        if compose:
            if not compose.is_file() or compose.is_symlink():
                raise ValueError("请选择常规 Compose 文件")
            shutil.copyfile(compose, pending / "compose.yml")
        if record:
            (pending / "container.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
            subprocess.run(["docker", "image", "save", "--output", str(pending / "image.tar"),
                            record["Image"]], check=True)
            if not (pending / "image.tar").stat().st_size:
                raise ValueError("镜像导出为空")
            current = inspect_stopped(container, data)
            if any(record[k] != current[k] for k in ("Id", "Image", "State")):
                raise ValueError("备份期间容器发生变化")
        if files(data) != original:
            raise ValueError("备份期间数据发生变化，请重新确认停服")
        manifest = {"format": "moviemuse-offline-1", "files": files(pending)}
        (pending / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8")


def verify(backup: Path) -> dict[str, str]:
    actual = files(backup)
    actual.pop("manifest.json", None)
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != "moviemuse-offline-1" or actual != manifest.get("files"):
        raise ValueError("备份文件缺失、变更或包含多余文件")
    validate_databases(backup / "data")
    return {key[5:]: value for key, value in actual.items() if key.startswith("data/")}


def restore(backup: Path, target: Path, owner: str = "") -> None:
    with new_directory(backup, target) as pending:
        expected = verify(backup)
        shutil.copytree(backup / "data", pending, dirs_exist_ok=True)
        if files(pending) != expected:
            raise ValueError("恢复副本校验失败")
        validate_databases(pending)
        pending.chmod(0o700)
        if owner:
            if not hasattr(os, "chown") or not re.fullmatch(r"[0-9]+:[0-9]+", owner):
                raise ValueError("属主仅支持 Linux 数字 UID:GID")
            uid, gid = map(int, owner.split(":"))
            for path in pending.rglob("*"):
                os.chown(path, uid, gid)
            os.chown(pending, uid, gid)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    save = commands.add_parser("create")
    save.add_argument("--data", type=Path, required=True)
    save.add_argument("--container", help="可选，同时导出已停止容器的配置和镜像")
    save.add_argument("--compose", type=Path)
    save.add_argument("--confirm-offline", action="store_true", required=True)
    check = commands.add_parser("verify")
    recover = commands.add_parser("restore")
    recover.add_argument("--to", type=Path, required=True)
    recover.add_argument("--owner", default="")
    for command in (save, check, recover):
        command.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "create":
        create(args.data, args.backup, container=args.container, compose=args.compose)
    elif args.action == "restore":
        restore(args.backup, args.to, args.owner)
    else:
        verify(args.backup)
    print(f"MovieMuse {args.action} OK")


if __name__ == "__main__":
    main()
