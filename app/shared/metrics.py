"""Local hardware and process probes. No model or GPU runtime initialization."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from .runtime import WINDOWS_CREATE_NO_WINDOW


WINDOWS_CPU_TIMES_LOCK = threading.Lock()
WINDOWS_CPU_TIMES_PREVIOUS: tuple[int, int, int] | None = None


def memory_summary() -> dict[str, object]:
    if os.name == "nt":
        try:
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            total = int(status.ullTotalPhys)
            available = int(status.ullAvailPhys)
            return {
                "total_bytes": total,
                "available_bytes": available,
                "used_percent": int(status.dwMemoryLoad),
                "label": f"{total / (1024 ** 3):.0f} GB",
            }
        except Exception:
            pass

    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        values: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                values[parts[0].rstrip(":")] = int(parts[1]) * 1024
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", 0)
        used_percent = round((1 - available / total) * 100) if total else 0
        return {
            "total_bytes": total,
            "available_bytes": available,
            "used_percent": used_percent,
            "label": f"{total / (1024 ** 3):.0f} GB" if total else "未知",
        }

    return {"total_bytes": 0, "available_bytes": 0, "used_percent": 0, "label": "未知"}


def runtime_memory_summary() -> dict[str, object]:
    result: dict[str, object] = {
        "threads": threading.active_count(),
        "process_rss_bytes": 0,
        "process_peak_rss_bytes": 0,
    }
    status_path = Path("/proc/self/status")
    if status_path.exists():
        try:
            values: dict[str, int] = {}
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                key, _, raw = line.partition(":")
                parts = raw.split()
                if parts and parts[0].isdigit():
                    values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1].lower() == "kb" else 1)
            result["process_rss_bytes"] = values.get("VmRSS", 0)
            result["process_peak_rss_bytes"] = values.get("VmHWM", 0)
            result["threads"] = values.get("Threads", threading.active_count())
        except Exception:
            pass

    cgroup_root = Path("/sys/fs/cgroup")

    def read_cgroup_value(name: str) -> int | str | None:
        path = cgroup_root / name
        if not path.exists():
            return None
        try:
            value = path.read_text(encoding="utf-8", errors="ignore").strip()
            return int(value) if value.isdigit() else value
        except Exception:
            return None

    cgroup: dict[str, object] = {}
    for key, filename in (
        ("current_bytes", "memory.current"),
        ("peak_bytes", "memory.peak"),
        ("limit_bytes", "memory.max"),
        ("swap_current_bytes", "memory.swap.current"),
        ("swap_limit_bytes", "memory.swap.max"),
    ):
        value = read_cgroup_value(filename)
        if value is not None:
            cgroup[key] = value
    for filename, target in (("memory.events", "events"), ("memory.stat", "stat")):
        path = cgroup_root / filename
        if not path.exists():
            continue
        try:
            parsed: dict[str, int] = {}
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                key, _, value = line.partition(" ")
                if value.strip().isdigit():
                    parsed[key] = int(value.strip())
            if target == "stat":
                parsed = {key: parsed.get(key, 0) for key in ("anon", "file", "shmem", "slab")}
            cgroup[target] = parsed
        except Exception:
            pass
    if cgroup:
        result["cgroup"] = cgroup
    return result


def gpu_summary() -> list[dict[str, object]]:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return []
    try:
        result = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=True,
            creationflags=WINDOWS_CREATE_NO_WINDOW,
        )
    except Exception:
        return []

    gpus: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 6:
            continue
        total = int(float(parts[1])) if parts[1].replace(".", "", 1).isdigit() else 0
        used = int(float(parts[2])) if parts[2].replace(".", "", 1).isdigit() else 0
        gpus.append(
            {
                "name": parts[0],
                "memory_total_mb": total,
                "memory_used_mb": used,
                "utilization_percent": int(float(parts[3])) if parts[3].replace(".", "", 1).isdigit() else 0,
                "temperature_c": int(float(parts[4])) if parts[4].replace(".", "", 1).isdigit() else 0,
                "driver": parts[5],
                "label": f"{parts[0]} · {total / 1024:.0f} GB",
            }
        )
    return gpus


def cpu_usage_from_system_times(
    previous: tuple[int, int, int],
    current: tuple[int, int, int],
) -> int:
    idle_delta = current[0] - previous[0]
    kernel_delta = current[1] - previous[1]
    user_delta = current[2] - previous[2]
    total_delta = kernel_delta + user_delta
    if total_delta <= 0:
        return 0
    busy_delta = max(0, total_delta - idle_delta)
    return max(0, min(100, round(busy_delta / total_delta * 100)))


def windows_system_cpu_times() -> tuple[int, int, int] | None:
    try:
        import ctypes

        class FileTime(ctypes.Structure):
            _fields_ = [("low", ctypes.c_ulong), ("high", ctypes.c_ulong)]

        idle = FileTime()
        kernel = FileTime()
        user = FileTime()
        if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None

        def value(item: FileTime) -> int:
            return (int(item.high) << 32) | int(item.low)

        return value(idle), value(kernel), value(user)
    except Exception:
        return None


def cpu_usage_percent() -> int:
    global WINDOWS_CPU_TIMES_PREVIOUS
    if os.name == "nt":
        current = windows_system_cpu_times()
        if current is None:
            return 0
        with WINDOWS_CPU_TIMES_LOCK:
            previous = WINDOWS_CPU_TIMES_PREVIOUS
            WINDOWS_CPU_TIMES_PREVIOUS = current
        return cpu_usage_from_system_times(previous, current) if previous else 0
    try:
        load = os.getloadavg()[0]
        return max(0, min(100, round(load / max(1, os.cpu_count() or 1) * 100)))
    except (AttributeError, OSError):
        return 0


def worker_safe_concurrency_limits(gpus: list[dict[str, Any]] | None = None) -> dict[str, int]:
    candidates = gpus if gpus is not None else gpu_summary()
    memory_mb = max(
        (int(item.get("memory_total_mb") or 0) for item in candidates if isinstance(item, dict)),
        default=0,
    )
    cpu_count = max(1, int(os.cpu_count() or 1))
    return {
        "subtitle": 2 if memory_mb >= 20 * 1024 else 1,
        "translation": max(1, min(2, cpu_count // 4)),
        "transcode": 2 if memory_mb >= 16 * 1024 else 1,
    }
