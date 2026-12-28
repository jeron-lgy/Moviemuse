"""Read-only observations of MDC-NG sidecars. They never establish ownership of a video."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

from ..scanner import normalize_catalog_digits

_LIMIT = 16 * 1024 * 1024
_PICTURES = {"poster.jpg": "海报", "thumb.jpg": "缩略图", "fanart.jpg": "背景图"}


class MetadataConflict(ValueError):
    """Only a positive, stable number mismatch requires human review."""


def _read(path: Path, uid: int, *, header=False):
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != uid
            or not 0 < before.st_size <= _LIMIT):
        raise ValueError("刮削文件来源或大小异常")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not os.path.samestat(opened, before) or opened.st_mtime_ns != before.st_mtime_ns
                or opened.st_size != before.st_size or opened.st_nlink != 1 or opened.st_uid != uid):
            raise ValueError("刮削文件正在变化")
        raw = stream.read(3 if header else before.st_size + 1)
    after = path.lstat()
    if (not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns
            or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size
            or not header and len(raw) != before.st_size):
        raise ValueError("刮削文件正在变化")
    identity = dict(device=before.st_dev, inode=before.st_ino, size=before.st_size, mtime_ns=before.st_mtime_ns)
    return raw, identity


def _number(value: str) -> str:
    # A trailing letter can be part of a complete standard-library ID.
    raw = value.strip().upper()
    plain = re.fullmatch(r"([A-Z]{2,16})[-_ ]?([0-9]{1,8})", raw)
    if plain:
        return plain[1] + "-" + normalize_catalog_digits(plain[2])
    return raw


def _movie(video: Path, uid: int):
    raw, identity = _read(video.with_suffix(".nfo"), uid)
    if b"<!DOCTYPE" in raw.upper():
        raise ValueError("不接受外部文档声明")
    movie = ET.fromstring(raw.decode("utf-8-sig"))
    if movie.tag != "movie":
        raise ValueError("NFO 尚未就绪")
    numbers = {(node.text or "").strip().upper() for node in movie.findall("num")}
    numbers -= {"", "-", "N/A", "NONE", "NULL", "UNKNOWN", "未知", "暂无"}
    for number in numbers:
        if _number(number) != _number(video.stem):
            # Never include arbitrary NFO text in a log or a task notification.
            other = number if re.fullmatch(r"[A-Z0-9_-]{1,48}", number) else "其他番号"
            raise MetadataConflict(f"NFO 番号 {other} 与当前影片 {video.stem} 不符")
    title = (movie.findtext("title") or "").strip()
    return title, bool(numbers and title), dict(identity=identity, sha256=hashlib.sha256(raw).hexdigest())


def _nfo(video: Path, uid: int):
    try:
        return _movie(video, uid)
    except MetadataConflict:
        raise
    except (OSError, ValueError, ET.ParseError):
        return "", False, None


def check_number(video: Path):
    """After validating the managed directory, recheck even a late-arriving NFO."""
    _nfo(video, os.geteuid() if hasattr(os, "geteuid") else 0)


def observe(video: Path, uid: int, *, summary=False, include_title=False) -> dict:
    """Read each field independently. A library sync only needs JPEG signatures."""
    files, missing = {}, []
    title, complete, receipt = _nfo(video, uid)
    if receipt:
        files[video.with_suffix(".nfo").name] = receipt
    if not complete:
        missing.append("NFO")
    for name, label in _PICTURES.items():
        try:
            paths = [video.with_name(prefix + name) for prefix in ("", video.stem + "-", video.stem + "_")]
            path, = [path for path in paths if os.path.lexists(path)]
            raw, identity = _read(path, uid, header=summary)
            if not raw.startswith(b"\xff\xd8\xff"):
                raise ValueError("图片尚未就绪")
            if not summary:
                files[path.name] = dict(identity=identity, sha256=hashlib.sha256(raw).hexdigest())
        except (OSError, ValueError):
            missing.append(label)
    if summary:
        return {"missing": missing, **({"title": title[:500]} if include_title and title else {})}
    result = dict(files=files, writer=uid, title=title, native=True)
    if missing:
        result["missing"] = missing
    return result
