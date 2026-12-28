"""Per-title journals and reversible, no-overwrite moves on the media volume."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from uuid import uuid4

import httpx

from .media_clients import check, Refused
from .scanner import VIDEO_EXTS

RETENTION = 7 * 86400


def inside(path, roots):
    return path.is_absolute() and ".." not in path.parts and any(
        root != path and path.is_relative_to(root) for root in roots)


def straight(path):
    check(path.resolve() == path.absolute() and not path.is_symlink(), "不处理符号链接或重定向目录")


def stamp(path):
    straight(path)
    s = path.lstat()
    check(stat.S_ISREG(s.st_mode), "仅支持普通文件")
    return dict(size=s.st_size, mtime=s.st_mtime_ns, device=s.st_dev, inode=s.st_ino, links=s.st_nlink)


def fingerprint(path):
    # Unraid shfs inode numbers can change across a reboot.
    h = hashlib.sha256()
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        for offset in sorted({0, max(0, size // 2 - 32768), max(0, size - 65536)}):
            stream.seek(offset)
            h.update(stream.read(65536))
    return h.hexdigest()


def subtitle_digest(path):
    info = stamp(path)
    check(info["links"] == 1 and 0 < info["size"] <= 16 * 2**20, "字幕为空、过大或存在硬链接")
    with path.open("rb") as stream:
        data = stream.read(info["size"] + 1)
    check(len(data) == info["size"] and stamp(path) == info, "字幕已变化，请重新预览")
    return hashlib.sha256(data).hexdigest()


def related(video, role):
    yield video, role
    peers = list(video.parent.iterdir())
    unique = not any(p != video and p.suffix.lower() in VIDEO_EXTS for p in peers)
    stem = re.escape(video.stem)
    match = re.compile(stem + r"(?:\.nfo|(?:\.[\w-]+){0,4}\.(?:srt|ass|ssa|vtt|sub|idx|sup)"
                       r"|(?:-(?:poster|thumb|fanart))?\.(?:jpg|png|webp|jpeg))$", re.I)
    for p in sorted(peers):
        if match.fullmatch(p.name) and (unique or not any(
                q != video and q.suffix.lower() in VIDEO_EXTS and p.name.casefold().startswith(q.stem.casefold()+".")
                for q in peers)):
            yield p, "配套文件"


def describe(p, role):
    return dict(path=str(p), role=role, **stamp(p))


def write_private(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(uuid4().hex + ".tmp")
    with tmp.open("xb") as stream:
        tmp.chmod(0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def save_json(path, value):
    write_private(path, json.dumps(value, ensure_ascii=False).encode())


def same(path, info):
    s = stamp(path)
    check(s["size"] == info["size"] and s["mtime"] == info["mtime"]
          and fingerprint(path) == info["fingerprint"], "文件已变化，未覆盖或删除")


def check_links(pairs, *, restored=False):
    """Check only relationships witnessed inside this manifest, never guess from equal bytes."""
    anchors = {}
    for src, dst, info in pairs:
        if not info.get("inode") or info.get("links", 1) < 2:
            continue
        identity = (info["device"], info["inode"])
        path = src if restored or not dst.exists() else dst
        if identity in anchors:
            check(path.samefile(anchors[identity]), "原片和播放版的硬链接关系已变化，请核对")
        else:
            anchors[identity] = path


def move(src, dst, info):
    straight(dst)
    check(not dst.exists(), "目标位置已占用")
    dst.parent.mkdir(parents=True, exist_ok=True)
    same(src, info)
    # link is atomic with respect to an existing destination. Never copy across mounts.
    os.link(src, dst, follow_symlinks=False)
    check(src.samefile(dst), "无法核实硬链接")
    src.unlink()


class Recycle:
    def __init__(self, data, trash, roots, subs, on_save=None):
        self.on_save = on_save
        self.dir = data / "media-recycle"
        self.bin = trash / "library"
        self.roots = roots
        self.subs = subs

    def read(self, key):
        check(re.fullmatch("[a-f0-9]{32}", key), "无效回收记录")
        row = json.loads((self.dir / (key + ".json")).read_bytes())
        check(row["key"] == key and row["bin"] == str(self.bin), "回收站目录已变化")
        return row

    def entries(self):
        for path in self.dir.glob("*.json"):
            yield self.read(path.stem)

    def save(self, row, state):
        if state in {"recycled", "restored", "purged", "review"}:
            row.setdefault("events", []).append(dict(at=time.time(), state=state))
        row.update(state=state)
        save_json(self.dir / (row["key"] + ".json"), row)
        if self.on_save:
            self.on_save(row)

    def files(self, row):
        for i, info in enumerate(row["files"]):
            src = Path(info["path"])
            dst = self.bin / row["key"] / (str(i) + src.suffix)
            check(inside(src, self.roots) and not inside(src, [self.bin.parent]), "恢复位置不在媒体目录内")
            straight(src)
            straight(dst)
            yield src, dst, info

    def holds_source(self, rows, playback, client):
        """Explain a missing source for display only. Restore still rechecks every file."""
        if len(rows) != 1:
            return False
        row = rows[0]
        current = playback.current
        try:
            seed = row["seed"]
            if (row["state"] != "recycled" or row.get("version_ref") != playback.reference
                    or row["av"] != current.job["av"] or seed["hash"] != current.job["hash"]
                    or seed["content_path"] != str(current.source)):
                return False
            (src, dst, info), = [pair for pair in self.files(row) if pair[2]["role"] == "做种原片"]
            record = current.job["record"]
            if (src != current.source or src.exists() or record["source"] != str(src)
                    or record["path"] != row["path"] or record["hash"] != seed["hash"]
                    or record["identity"]["size"] != info["size"] or record["identity"]["mtime_ns"] != info["mtime"]):
                return False
            same(dst, info)
            backup = self.dir / (row["key"] + ".torrent")
            straight(backup)
            client.check_seed(seed, backup.read_bytes())
            return True
        except (OSError, KeyError, TypeError, ValueError):
            return False

    def preserve_subtitles(self, row):
        for op in row.get("subtitles", []):
            src, dst = Path(op["source"]), Path(op["target"])
            check(inside(dst, self.roots) and not inside(dst, [self.bin.parent]), "字幕目标超出范围")
            straight(dst)
            check(subtitle_digest(src) == op["sha256"], "源字幕已变化")
            if op["action"] == "reuse":
                check(stamp(dst) == op["existing"] and subtitle_digest(dst) == op["sha256"], "保留字幕已变化")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            straight(dst)
            temp = dst.parent / (".mm-" + uuid4().hex + ".tmp")
            out = temp.open("xb")
            try:
                with out:
                    with src.open("rb") as stream:
                        out.write(stream.read(16 * 2**20 + 1))
                    out.flush()
                    os.fsync(out.fileno())
                check(subtitle_digest(temp) == op["sha256"], "迁移字幕校验失败")
                os.link(temp, dst, follow_symlinks=False)
            finally:
                temp.unlink(missing_ok=True)
            op["published"] = stamp(dst)
            self.save(row, "preparing")
            check(subtitle_digest(dst) == op["sha256"], "目标字幕校验失败")

    def undo_subtitles(self, row):
        # Never remove existing tracks or a user edit, even after an interrupted restore.
        for op in row.get("subtitles", []):
            if op.get("published") and op["action"] != "reuse":
                dst = Path(op["target"])
                try:
                    if (inside(dst, self.roots) and not inside(dst, [self.bin.parent])
                            and stamp(dst) == op["published"] and subtitle_digest(dst) == op["sha256"]):
                        dst.unlink()
                except (OSError, Refused):
                    continue

    def put(self, plan, client):
        seed = plan["seed"]
        row = dict(plan, key=uuid4().hex, created=time.time(), bin=str(self.bin),
                   subtitles=[dict(op) for op in plan.get("subtitles", [])],
                   files=[dict(f, fingerprint=fingerprint(Path(f["path"]))) for f in plan["files"]])
        pairs = list(self.files(row))
        for src, dst, info in pairs:
            current = stamp(src)
            check(all(current[k] == info[k] for k in current), "文件在确认时发生变化")
            check(not dst.exists(), "回收站已占用")
        raw = client.export(seed["hash"]) if seed else None
        if raw:
            write_private(self.dir / (row["key"] + ".torrent"), raw)
        self.save(row, "preparing")
        try:
            self.preserve_subtitles(row)
            if row["block"]:
                self.subs.exclude_download(row["av"], row["key"])
            if seed:
                client.detach(seed)
            for src, dst, info in pairs:
                move(src, dst, info)
            if any(info["role"] == "标准库归属标记" for _, _, info in pairs):
                folder = Path(row["path"]).parent
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            if row["subscription"]:
                self.subs.change_recycled_subscription(row["subscription"])
            self.save(row, "recycled")
        except Exception as exc:
            self.save(row, "review")
            try:
                self.restore(row, client)
            except Exception:
                raise Refused("未完成，请在回收站检查并恢复") from exc
            if row["state"] == "verifying":
                raise Refused("操作中止，文件已回滚，种子校验进度可在回收站查看") from exc
            raise Refused("操作中止，已回滚，原种请在 qB 核对做种状态") from exc
        return row["key"]

    def restore(self, row, client):
        if row["state"] == "verifying" or (row["state"] == "restored" and row.get("verification")):
            return
        check(row["state"] in {"review","preparing","recycled","restoring"}, "此记录不可恢复")
        pairs = list(self.files(row))
        for src, dst, info in pairs:
            if row["state"] == "recycled":
                check(dst.exists() and not src.exists(), "原路径被占用或回收文件缺失")
            if dst.exists():
                check(not src.exists() or src.samefile(dst), "原位置已有其他文件")
            same(dst if dst.exists() else src, info)
        check_links(pairs)
        seed = row["seed"]
        raw = (self.dir / (row["key"] + ".torrent")).read_bytes() if seed else None
        if seed:
            client.check_seed(seed, raw)
            seed.setdefault("downloader", client.downloader_id())
            check(any(str(src) == seed["content_path"] and info["role"] == "做种原片"
                      for src, _, info in pairs), "回收清单缺少做种原片")
            current = client.restored_torrent(seed)
            check(not current or row["state"] != "recycled", "原种已被重新添加")
        self.save(row, "restoring")
        for src, dst, info in reversed(pairs):
            if dst.exists():
                if src.exists():
                    check(src.samefile(dst), "原位置已有其他文件")
                    dst.unlink()
                else:
                    move(dst, src, info)
        check_links(pairs, restored=True)
        if row["subscription"]:
            self.subs.change_recycled_subscription(row["subscription"], restore=True)
        if row["block"]:
            self.subs.exclude_download(row["av"], row["key"], remove=True)
        self.undo_subtitles(row)
        if not seed:
            self.save(row, "restored")
            self.finish(row)
            return

        # Everything reversible is back in place. Persist the add intent before network I/O.
        # Neither a lost acknowledgement nor a repeated click may post the same backup again.
        now = time.time()
        verification = row["verification"] = dict(phase="pending", message="文件已还原，等待种子校验",
            started=now, intent=now, next=now+3, attempt=1)
        if current:
            # Compensation before detach or a legacy, interrupted restore. Never drive a
            # task we didn't add. Even a matching path is not evidence of ownership.
            verification.update(phase="review", message="文件已还原，qB 已有同名任务，请在下载器核对",
                                external=True)
            self.save(row, "verifying")
            return
        self.save(row, "verifying")
        try:
            client.restore(seed, raw)
            verification["added"] = True
        except httpx.HTTPError:
            verification.update(phase="waiting", message="文件已还原，等待 qB 确认添加结果")
        except Refused as exc:
            verification.update(phase="review", message=str(exc), external=True)
        self.save(row, "verifying")

    def purge(self, row):
        check(row["state"] in {"recycled","purging"} and time.time() >= row["created"] + RETENTION,
              "回收保护期为 7 天")
        pairs = list(self.files(row))
        for _, dst, info in pairs:
            if row["state"] != "purging" or dst.exists():
                same(dst, info)
        self.save(row, "purging")
        for _, dst, info in pairs:
            if dst.exists():
                same(dst, info)
                dst.unlink()
        self.save(row, "purged")
        self.finish(row)

    def finish(self, row):
        (self.dir / (row["key"] + ".torrent")).unlink(missing_ok=True)
        folder = self.bin / row["key"]
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
