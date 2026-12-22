"""Space checks and management of files owned by a recorded transcode attempt."""

from __future__ import annotations

import os
import re
import shutil
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .ffmpeg import probe_video_duration, run_ffprobe
from .path_policy import path_is_within
from .transcode_output import check_video_streams, output_digest


class StorageError(OSError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_space_lock = threading.RLock()
_reservations: dict[str, dict[int, int]] = {}


def _volume_key(directory: Path) -> str:
    # Account for separate mounts beneath a single drive/root. Windows UNC
    # shares can report a zero serial, in which case use their share root.
    device = directory.stat().st_dev
    return str(device) if device else directory.resolve().anchor.casefold()


def estimate_output_bytes(source: Path) -> int:
    try:
        percent = max(1, int(os.getenv("TRANSCODE_ESTIMATE_PERCENT", "100")))
    except ValueError:
        percent = 100
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise StorageError("input_unavailable", "无法读取输入文件大小，未启动转码") from exc
    return (size * percent + 99) // 100


@dataclass
class SpaceReservation:
    """Reserve future writes only. Already written bytes reduce actual disk free space."""
    estimate: int
    volume: str = ""

    def release(self) -> None:
        with _space_lock:
            active = _reservations.get(self.volume)
            if active is not None:
                active.pop(id(self), None)
                if not active:
                    del _reservations[self.volume]
            self.volume = ""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()


def volume_status(directory: Path, *, data: bool = False) -> dict[str, Any]:
    key, default = ("TRANSCODE_DATA_MIN_FREE_MB", 64) if data else ("TRANSCODE_MIN_FREE_MB", 1024)
    try:
        reserve = max(0, int(os.getenv(key, str(default)))) * 1024 ** 2
    except ValueError:
        reserve = default * 1024 ** 2
    result = {"path": str(directory), "reserve_bytes": reserve, "free_bytes": None}
    try:
        key = _volume_key(directory)
        with _space_lock:
            available = shutil.disk_usage(directory).free
            reserved = sum(_reservations.get(key, {}).values())
    except OSError:
        return {**result, "status": "unavailable"}
    return {**result, "free_bytes": available, "reserved_bytes": reserved,
            "available_bytes": max(0, available - reserved - reserve),
            "status": "low" if available < reserve + reserved else "ok"}


def check_space(output: Path, data_dir: Path, *, required_bytes: int = 0,
                reservation: SpaceReservation | None = None, staged: Path | None = None,
                finished: bool = False, database_only: bool = False) -> None:
    with _space_lock:
        try:
            key = _volume_key(output.parent)
            if reservation and reservation.volume and key != reservation.volume:
                raise StorageError("disk_unavailable", "转码过程中输出卷发生变化")
            written = 0
            if staged and not finished:
                try:
                    written = staged.stat().st_size
                except FileNotFoundError:
                    pass  # The encoder may not have opened its output yet.
        except StorageError:
            raise
        except OSError as exc:
            raise StorageError("disk_unavailable", "无法核对输出目录或临时文件") from exc
        if reservation:
            required_bytes = 0 if finished else max(0, reservation.estimate - written)
        previous = _reservations.get(key, {}).get(id(reservation), 0)
        _check_volumes(output, data_dir, key, required_bytes - previous, database_only)
        if reservation:
            reservation.volume = key
            _reservations.setdefault(key, {})[id(reservation)] = required_bytes


def _check_volumes(output: Path, data_dir: Path, key: str, additional: int, database_only: bool) -> None:
    for directory, label, data in ((output.parent, "输出目录", False), (data_dir, "任务数据库", True)):
        if database_only and not data:
            continue
        volume = volume_status(directory, data=data)
        if volume["status"] == "unavailable":
            raise StorageError("disk_unavailable", f"无法读取{label}剩余空间，请检查挂载和权限")
        try:
            same_volume = not data or _volume_key(directory) == key
        except OSError as exc:
            raise StorageError("disk_unavailable", "无法核对任务数据卷") from exc
        required = volume["reserve_bytes"] + volume["reserved_bytes"] + (additional if same_volume else 0)
        if volume["free_bytes"] < required:
            free = volume["free_bytes"] // 1024 ** 2
            reserve = (required + 1024 ** 2 - 1) // 1024 ** 2
            raise StorageError("disk_space_low", f"{label}仅剩 {free} MiB，低于所需空间 {reserve} MiB")


def stamp(info: os.stat_result) -> str:
    # JSON numbers alone lose precision for Windows file IDs and nanosecond timestamps.
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def artifact_record(job: dict[str, Any]) -> dict[str, Any] | None:
    if not job.get("temporary_path") or job.get("status") not in {"failed", "cancelled", "worker_done"}:
        return None
    temporary = Path(job["temporary_path"])
    output = Path(job["output_path"])
    if temporary.parent != output.parent or not re.fullmatch(r"\.moviemuse-[0-9a-f]{32}\.part", temporary.name):
        return None
    record = {key: job.get(key, "") for key in (
        "id", "task_id", "av_id", "status", "error_code", "temporary_path", "output_path", "input_path",
        "target_codec", "finished_at",
    )}
    try:
        record["original_stamp"] = stamp(temporary.lstat())
    except FileNotFoundError:
        if job["status"] == "worker_done":
            return None
    except (OSError, ValueError):
        pass
    try:
        record["output_stamp"] = stamp(output.lstat())
    except FileNotFoundError:
        if not record.get("original_stamp"):
            return None
    except (OSError, ValueError):
        pass
    return record


def inspect_file(path: Path, roots: list[Path]) -> dict[str, Any]:
    try:
        if not path.is_absolute() or not path_is_within(path, roots):
            return {"state": "outside"}
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path or not info.st_ino:
            return {"state": "unsafe"}
        return {"state": "present", "size": info.st_size, "mtime": info.st_mtime,
                "stamp": stamp(info), "links": info.st_nlink}
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, RuntimeError, ValueError):
        return {"state": "unavailable"}


def inspect_artifact(record: dict[str, Any], roots: list[Path], busy: bool) -> dict[str, Any]:
    temporary, output = Path(record["temporary_path"]), Path(record["output_path"])
    temp = inspect_file(temporary, roots)
    # A later retry may have published successfully at this same destination.
    final = inspect_file(output, roots) if record.get("output_stamp") else {"state": "missing"}
    if final.get("stamp") and final["stamp"] != record.get("output_stamp"):
        final = {"state": "missing"}
    managed = (temporary.parent == output.parent and temporary != output
               and re.fullmatch(r"\.moviemuse-[0-9a-f]{32}\.part", temporary.name)
               and temporary != Path(record["input_path"]))
    safe = (managed and temp["state"] == "present" and temp["links"] == 1
            and temp["stamp"] == record.get("original_stamp"))
    return {**record, "temporary": temp, "output": final, "busy": busy,
            "can_clean": bool(safe and not busy and record["status"] in {"failed", "cancelled"})}


def check_recorded_output(record: dict[str, Any], roots: list[Path]) -> dict[str, Any]:
    output = Path(record["output_path"])
    source = Path(record.get("input_path") or "")
    before = inspect_file(output, roots)
    if record.get("output_stamp") and record["output_stamp"] != before.get("stamp"):
        return {"ok": False, "reason": "成品已变化，请重新核对"}
    if before["state"] != "present" or before["size"] < 4096:
        return {"ok": False, "reason": "成品不可读取或文件过小"}
    if record.get("output_sha256"):
        try:
            if output_digest(output) != record["output_sha256"]:
                return {"ok": False, "reason": "成品内容与接收端发布记录不一致"}
        except (OSError, ValueError):
            return {"ok": False, "reason": "无法复核成品身份，请检查文件"}
    try:
        result = check_video_streams(
            output, run_ffprobe(output), record.get("target_codec", ""),
            lambda: probe_video_duration(str(source)) if inspect_file(source, roots)["state"] == "present" else 0,
        )
    except Exception:
        return {"ok": False, "reason": "ffprobe 无法读取成品"}
    if inspect_file(output, roots) != before:
        return {"ok": False, "reason": "校验期间文件已变化，请刷新后重试"}
    return {key: result[key] for key in ("ok", "reason", "codec_name", "duration", "width", "height", "source_duration")
            if key in result}
