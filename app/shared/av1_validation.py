"""One read-only inspection at a time, addressed by the publishing Worker job."""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path

from fastapi import HTTPException

from . import av1_sampling
from .compute_protocol import VERSION
from .path_policy import require_path_within
from .transcode_output import file_identity, output_digest


def decode_file(path: Path) -> None:
    # Strict software decoding avoids hardware decoders masking corrupt frames.
    # No console output. The private Windows job closes the child on Worker exit.
    from .transcode import _launch_ffmpeg, _stop_process

    cmd = [os.getenv("FFMPEG_BIN") or "ffmpeg", "-nostdin", "-v", "quiet", "-xerror",
           "-abort_on", "empty_output_stream", "-threads", "12", "-i", str(path),
           "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"]
    child = _launch_ffmpeg(cmd)
    try:
        if child.wait(timeout=21600) != 0:
            raise ValueError("AV1 全片解码失败")
    finally:
        if child.poll() is None:
            _stop_process(child)
        child.stderr.close()


def request_binding(job, device):
    return dict(protocol_version=VERSION, worker_id=device, task_id=job["task_id"],
                job_id=job["id"], output_sha256=job["output_sha256"],
                size=job["publication"]["size"])


class DecodeVerifier:
    """Retries join the same decode. A lost in-flight check is safe to repeat."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = None
        self.progress = {}
        self.results = OrderedDict()
        self.current = None

    def activity(self):
        """Local UI only. Do not expose bindings or let the UI drive verification."""
        with self.lock:
            if not self.current:
                return None
            return dict(self.current, **{k: self.progress[k] for k in
                                       ("mode", "decoder", "progress") if k in self.progress})

    def request(self, job, payload, device, roots, *, reconfirm=None):
        recheck = (job.get("status") == "failed" and job.get("publication_recheck") is True
                   and job.get("error_code") == "worker_output_unconfirmed"
                   and payload.get("policy") == av1_sampling.POLICY)
        if ((job.get("status") != "worker_done" and not recheck) or job.get("worker_id") != device or not device
                or not job.get("task_id") or job.get("target_codec") != "av1"
                or not (job.get("publication") or {}).get("size")
                or not re.fullmatch("[0-9a-f]{64}", job.get("output_sha256") or "")):
            raise HTTPException(409, "无法核对成品发布记录")
        binding = request_binding(job, device)
        if payload.get("policy") == av1_sampling.POLICY:
            binding["policy"] = av1_sampling.POLICY
        if payload != binding:
            raise HTTPException(409, "验收请求与成品记录不匹配")
        # Never open a path supplied by the caller.
        path = Path(job["output_path"])
        try:
            if require_path_within(path, roots, "成品") != path:
                raise ValueError()
            stamp = self.stamp(path)
            if (stamp[2] != binding["size"] or (recheck and
                    (stamp[3] != job["publication"].get("mtime_ns") or path.stat().st_nlink != 1))):
                raise ValueError()
        except ValueError as exc:
            raise HTTPException(409, "成品路径或大小已变化") from exc
        except OSError as exc:
            raise HTTPException(503, "成品暂不可读") from exc
        profile = job.get("encoder_profile") or job.get("target_encoder") or "legacy"
        key = (*binding.values(), str(path), profile, stamp)
        with self.lock:
            if key in self.results:
                result = self.results[key]
                if result["status"] == "retry":
                    del self.results[key]
                return dict(result)
            if self.active is None:
                self.active = key
                self.current = dict(job_id=job["id"], started_at=time.time())
                self.progress = dict(mode="checksum", progress=0)
                try:
                    changed = recheck or stamp[:4] != tuple(job["publication"].get(k) for k in
                                                            ("device", "inode", "size", "mtime_ns"))
                    callback = (lambda: reconfirm(job, stamp)) if changed and reconfirm else None
                    threading.Thread(target=self.run, args=(path, binding, key, callback),
                                     name="av1-inspect", daemon=True).start()
                except Exception:
                    self.active = None
                    self.current = None
                    raise
            if self.active == key:
                return dict(binding, status="running", **self.progress)
            return dict(binding, status="busy")

    @staticmethod
    def stamp(path):
        identity = file_identity(path)
        return (identity["device"], identity["inode"], identity["size"], identity["mtime_ns"],
                path.lstat().st_ctime_ns)

    def run(self, path, binding, key, reconfirm=None):
        started = time.monotonic()
        status = "retry"

        def report(**fields):
            with self.lock:
                self.progress.update(fields)

        try:
            digest = output_digest(path, progress=lambda value: report(progress=round(value, 3)))
            if digest != binding["output_sha256"] or self.stamp(path) != key[-1]:
                raise ValueError("成品变化")
            profile = None
            if binding.get("policy") == av1_sampling.POLICY:
                profile = av1_sampling.inspect_av1(path, key[-2], report)
            else:
                # Previous controllers requested a strict full pass.
                report(mode="full", decoder="cpu", progress=0)
                decode_file(path)
            if self.stamp(path) != key[-1]:
                raise ValueError("验收期间成品发生变化")
            if reconfirm and not reconfirm():
                raise ValueError("无法确认迁移后的成品")
            status = "verified"
            report(progress=1)
            if profile:
                try:
                    av1_sampling.remember(profile)
                except OSError:
                    pass  # A missing cache means another full pass next time.
        except (ValueError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            status = "failed"
        except OSError:
            pass  # A share outage must not authorize a switch.
        finally:
            with self.lock:
                self.results[key] = dict(binding, status=status, seconds=round(time.monotonic()-started, 2),
                                         **self.progress)
                while len(self.results) > 128:
                    self.results.popitem(last=False)
                self.active = None
                self.current = None


verifier = DecodeVerifier()
