from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MODEL_CATALOG: tuple[dict[str, Any], ...] = (
    {"id": "large-v3-turbo", "repo_id": "Systran/faster-whisper-large-v3-turbo", "label": "large-v3-turbo", "size_bytes": 2_620_000_000},
    {"id": "large-v3", "repo_id": "Systran/faster-whisper-large-v3", "label": "large-v3", "size_bytes": 3_220_000_000},
    {"id": "medium", "repo_id": "Systran/faster-whisper-medium", "label": "medium", "size_bytes": 1_530_000_000},
    {"id": "small", "repo_id": "Systran/faster-whisper-small", "label": "small", "size_bytes": 520_000_000},
    {"id": "base", "repo_id": "Systran/faster-whisper-base", "label": "base", "size_bytes": 290_000_000},
)
MODEL_BY_ID = {item["id"]: item for item in MODEL_CATALOG}
REQUIRED_MODEL_FILES = ("config.json", "model.bin", "tokenizer.json")


def directory_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


@dataclass
class DownloadControl:
    pause: threading.Event
    cancel: threading.Event


class WorkerModelService:
    """Manage model files only. Model activation remains owned by MovieMuse."""

    def __init__(self, model_dir: Path) -> None:
        self.model_dir = model_dir
        self.download_dir = model_dir / ".downloads"
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._controls: dict[str, DownloadControl] = {}

    def _catalog_item(self, model_id: str) -> dict[str, Any]:
        item = MODEL_BY_ID.get(model_id)
        if not item:
            raise ValueError("不支持的 Whisper 模型")
        return item

    def validate(self, model_id: str) -> dict[str, Any]:
        self._catalog_item(model_id)
        target = self.model_dir / model_id
        missing = [name for name in REQUIRED_MODEL_FILES if not (target / name).is_file()]
        return {
            "valid": target.is_dir() and not missing,
            "missing_files": missing,
            "checked_at": time.time(),
        }

    def models(self, active_model: str = "") -> list[dict[str, Any]]:
        active_name = Path(str(active_model or "")).name
        jobs = {str(job.get("model_id")): job for job in self.downloads() if job.get("state") not in {"completed", "failed", "cancelled"}}
        result: list[dict[str, Any]] = []
        for item in MODEL_CATALOG:
            model_id = str(item["id"])
            path = self.model_dir / model_id
            validation = self.validate(model_id)
            installed = path.is_dir()
            job = jobs.get(model_id)
            result.append({
                **item,
                "path": str(path),
                "installed": installed,
                "verified": bool(validation["valid"]),
                "missing_files": validation["missing_files"],
                "active": model_id == active_name,
                "actual_size_bytes": directory_size(path),
                "modified_at": path.stat().st_mtime if installed else None,
                "status": str(job.get("state")) if job else ("installed" if installed else "not_downloaded"),
                "download": job,
            })
        return result

    def storage(self) -> dict[str, Any]:
        self.model_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.model_dir)
        return {
            "path": str(self.model_dir),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "model_bytes": directory_size(self.model_dir) - directory_size(self.download_dir),
        }

    def downloads(self) -> list[dict[str, Any]]:
        with self._lock:
            snapshots = [dict(value) for value in self._jobs.values()]
        for item in snapshots:
            staging = Path(str(item.get("staging_dir") or ""))
            if staging.exists() and item.get("state") in {"queued", "downloading", "pausing", "paused", "cancelling"}:
                item["downloaded_bytes"] = min(directory_size(staging), int(item.get("total_bytes") or 0) or directory_size(staging))
                total = int(item.get("total_bytes") or 0)
                item["progress"] = round((int(item["downloaded_bytes"]) / total) * 100, 1) if total else 0
        return sorted(snapshots, key=lambda item: float(item.get("created_at") or 0), reverse=True)

    def start_download(self, model_id: str) -> dict[str, Any]:
        item = self._catalog_item(model_id)
        if self.validate(model_id)["valid"]:
            raise FileExistsError("模型已经安装")
        with self._lock:
            for existing in self._jobs.values():
                if existing.get("model_id") == model_id and existing.get("state") not in {"completed", "failed", "cancelled"}:
                    return dict(existing)
            job_id = uuid.uuid4().hex
            staging = self.download_dir / f"{model_id}-{job_id}.partial"
            job = {
                "id": job_id,
                "model_id": model_id,
                "repo_id": item["repo_id"],
                "state": "queued",
                "progress": 0,
                "downloaded_bytes": 0,
                "total_bytes": int(item["size_bytes"]),
                "current_file": "",
                "error": "",
                "created_at": time.time(),
                "updated_at": time.time(),
                "staging_dir": str(staging),
            }
            self._jobs[job_id] = job
            self._controls[job_id] = DownloadControl(threading.Event(), threading.Event())
        threading.Thread(target=self._download, args=(job_id,), name=f"whisper-download-{model_id}", daemon=True).start()
        return dict(job)

    def _update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)
                self._jobs[job_id]["updated_at"] = time.time()

    def _download(self, job_id: str) -> None:
        with self._lock:
            job = dict(self._jobs[job_id])
            control = self._controls[job_id]
        staging = Path(job["staging_dir"])
        target = self.model_dir / str(job["model_id"])
        try:
            from huggingface_hub import HfApi, hf_hub_download

            staging.mkdir(parents=True, exist_ok=True)
            self._update(job_id, state="downloading")
            info = HfApi().model_info(str(job["repo_id"]), files_metadata=True)
            siblings = [
                sibling for sibling in (info.siblings or [])
                if sibling.rfilename and not sibling.rfilename.startswith(".") and sibling.rfilename not in {"README.md", "LICENSE"}
            ]
            total = sum(int(sibling.size or 0) for sibling in siblings) or int(job["total_bytes"])
            self._update(job_id, total_bytes=total)
            for sibling in siblings:
                if control.cancel.is_set():
                    raise InterruptedError("下载已取消")
                while control.pause.is_set():
                    self._update(job_id, state="paused")
                    if control.cancel.wait(0.25):
                        raise InterruptedError("下载已取消")
                self._update(job_id, state="downloading", current_file=sibling.rfilename)
                hf_hub_download(
                    repo_id=str(job["repo_id"]),
                    filename=sibling.rfilename,
                    revision=getattr(info, "sha", None),
                    local_dir=str(staging),
                )
                self._update(job_id, downloaded_bytes=directory_size(staging))
            missing = [name for name in REQUIRED_MODEL_FILES if not (staging / name).is_file()]
            if missing:
                raise RuntimeError(f"模型文件不完整：{', '.join(missing)}")
            manifest = {
                "model_id": job["model_id"],
                "repo_id": job["repo_id"],
                "revision": getattr(info, "sha", ""),
                "installed_at": time.time(),
            }
            (staging / ".moviemuse-model.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if target.exists():
                raise FileExistsError("目标模型目录已经存在")
            staging.replace(target)
            self._update(job_id, state="completed", progress=100, downloaded_bytes=directory_size(target), finished_at=time.time(), staging_dir="")
        except InterruptedError:
            shutil.rmtree(staging, ignore_errors=True)
            self._update(job_id, state="cancelled", error="", finished_at=time.time(), staging_dir="")
        except Exception as exc:
            self._update(job_id, state="failed", error=str(exc), finished_at=time.time())

    def pause(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            control = self._controls.get(job_id)
            if not control or job_id not in self._jobs:
                raise KeyError(job_id)
            control.pause.set()
            self._jobs[job_id]["state"] = "pausing"
            return dict(self._jobs[job_id])

    def resume(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            control = self._controls.get(job_id)
            if not control or job_id not in self._jobs:
                raise KeyError(job_id)
            control.pause.clear()
            self._jobs[job_id]["state"] = "downloading"
            return dict(self._jobs[job_id])

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            control = self._controls.get(job_id)
            if not control or job_id not in self._jobs:
                raise KeyError(job_id)
            control.cancel.set()
            control.pause.clear()
            self._jobs[job_id]["state"] = "cancelling"
            return dict(self._jobs[job_id])

    def remove(self, model_id: str, active_model: str) -> None:
        self._catalog_item(model_id)
        if Path(str(active_model or "")).name == model_id:
            raise PermissionError("当前生效模型由 MovieMuse 控制端管理，不能在算力端删除")
        target = (self.model_dir / model_id).resolve()
        root = self.model_dir.resolve()
        if target.parent != root:
            raise ValueError("无效模型路径")
        if target.exists():
            shutil.rmtree(target)

