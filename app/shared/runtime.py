"""Process settings, paths and clocks common to both launch modes."""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .subtitle_service import load_compute_config


BASE_DIR = Path(__file__).resolve().parents[1]


PROCESS_STARTED_AT = time.time()
WINDOWS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def split_dirs(value: str) -> list[Path]:
    return [Path(item.strip()) for item in value.split(";") if item.strip()]


def settings() -> tuple[list[Path], Path, Path]:
    default_media = "sample-media" if os.name == "nt" else "/media"
    default_trash = "trash" if os.name == "nt" else "/trash"
    default_data = "data" if os.name == "nt" else "/data"
    media_dirs = split_dirs(os.getenv("MEDIA_DIRS", default_media))
    trash_dir = Path(os.getenv("TRASH_DIR", default_trash))
    data_dir = Path(os.getenv("APP_DATA_DIR", default_data))
    return media_dirs, trash_dir, data_dir


LOCAL_TIMEZONE = os.getenv("MOVIEMUSE_TIMEZONE", "Asia/Shanghai")


def local_now() -> datetime:
    try:
        return datetime.now(ZoneInfo(LOCAL_TIMEZONE))
    except Exception:
        return datetime.now()


def local_time_text(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return local_now().strftime(fmt)


def resolved_roots(paths: list[Path]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for path in paths:
        try:
            roots.append(path.resolve())
        except OSError:
            roots.append(path.absolute())
    return tuple(roots)


def is_under_any(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(is_relative_to(path, root) for root in roots)


def compute_node_only() -> bool:
    return os.getenv("COMPUTE_NODE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}


def frontend_api_token() -> str:
    _, _, data_dir = settings()
    return str(load_compute_config(data_dir).get("subtitle_api_token") or os.getenv("SUBTITLE_API_TOKEN", "")).strip()


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
