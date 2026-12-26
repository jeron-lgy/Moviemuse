"""Private, bounded AV1 decode tests on the paired compute node."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import threading
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from .ffmpeg import run_ffprobe, WINDOWS_CREATE_NO_WINDOW
from .runtime import settings

POLICY = "adaptive-v1"
_HARDWARE = {
    "nvdec": ("cuda", "cuda", "av1_cuvid"),
    "qsv": ("qsv", "qsv", "av1_qsv"),
    "d3d11va": ("d3d11va", "d3d11", "av1"),
    "vaapi": ("vaapi", "vaapi", "av1"),
}
# Only device setup errors may fall back to another decoder without a full check.
_UNAVAILABLE = (
    b"cannot load libcuda", b"cannot load nvcuda", b"cannot load cuvid",
    b"no cuda-capable device", b"no device available for decoder",
    b"device creation failed", b"failed to initialise vaapi",
    b"failed to initialise d3d11", b"unsupported bit depth",
    b"hardware does not support", b"unsupported chroma format",
    b"cannot init cuda", b"unsupported codec", b"unknown decoder",
)


class DeviceUnavailable(Exception):
    pass


def fingerprint(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def encoder_profile(job):
    # No user-supplied templates or paths in persisted receipts.
    return fingerprint({k: job.get(k) for k in (
        "target_codec", "target_encoder", "crf", "preset", "preset_flag",
        "ffmpeg_mode", "ffmpeg_custom_template")})


def _query(command):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                creationflags=WINDOWS_CREATE_NO_WINDOW)
        if not result.returncode:
            return result.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def devices():
    ffmpeg = shutil.which(os.getenv("FFMPEG_BIN") or "ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("缺少 FFmpeg")
    hw = _query([ffmpeg, "-hide_banner", "-hwaccels"]).split()
    decoders = _query([ffmpeg, "-hide_banner", "-decoders"]).split()
    available = [key for key, (api, _, decoder) in _HARDWARE.items() if api in hw and decoder in decoders
                 and (key != "vaapi" or Path("/dev/dri").is_dir())]
    driver = ""
    busy = False
    nvidia = shutil.which("nvidia-smi")
    if "nvdec" in available and nvidia:
        rows = _query([nvidia, "--query-gpu=driver_version,utilization.decoder",
                       "--format=csv,noheader,nounits"]).splitlines()
        if rows:
            driver, _, usage = rows[0].partition(",")
            busy = usage.strip().isdigit() and int(usage) >= 85
    # With NVDEC saturated, D3D11 may open the same physical engine.
    info = Path(ffmpeg).stat()
    return ([] if busy else available), ("busy" if busy else ""), [driver, info.st_size, info.st_mtime_ns]


def media_clock(path):
    probe = run_ffprobe(path)
    videos = [s for s in probe["streams"] if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    if len(videos) != 1 or videos[0].get("codec_name") != "av1":
        raise ValueError("成品视频不唯一或格式异常")
    stream = videos[0]
    duration = float(probe["format"]["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("时长异常")
    try:
        fps = float(Fraction(stream.get("avg_frame_rate") or "0"))
    except (ValueError, ZeroDivisionError):
        fps = 0
    return duration, fps


def windows(duration):
    if duration <= 36:
        return [(0, duration)]
    return [(0, 12), (round(duration / 2 - 6, 3), 12), (round(duration - 12, 3), 12)]


def decode(path, duration, fps, engine="cpu", start=None, progress=None):
    """Drain stderr concurrently. Count both frames and elapsed media time."""
    from .transcode import _launch_ffmpeg, _stop_process

    cmd = [os.getenv("FFMPEG_BIN") or "ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
           "-xerror", "-abort_on", "empty_output_stream", "-nostats", "-progress", "pipe:2"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if engine == "cpu":
        cmd += ["-threads", str(max(1, min(12, (os.cpu_count() or 2) // 2)))]
    else:
        api, fmt, decoder = _HARDWARE[engine]
        cmd += ["-hwaccel", api, "-hwaccel_output_format", fmt, "-c:v", decoder]
    cmd += ["-i", str(path)]
    if start is not None:
        cmd += ["-t", str(duration)]
    cmd += ["-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"]
    info = {}
    errors = bytearray()
    child = _launch_ffmpeg(cmd)

    def drain():
        for line in iter(child.stderr.readline, b""):
            key, sep, value = line.strip().partition(b"=")
            if sep and key in (b"frame", b"out_time_us", b"progress"):
                info[key] = value
                if progress and key == b"out_time_us" and value.isdigit():
                    progress(min(.999, int(value) / 1e6 / duration))
            elif len(errors) < 8192 and (not sep or b" " in key):
                errors.extend(line[:512].lower())

    reader = threading.Thread(target=drain, name="av1-decode-progress", daemon=True)
    reader.start()
    try:
        code = child.wait(timeout=21600 if start is None else 90)
    finally:
        if child.poll() is None:
            _stop_process(child)
        reader.join()
        child.stderr.close()
    frames = int(info.get(b"frame", 0))
    if code and engine != "cpu" and not frames and any(x in errors for x in _UNAVAILABLE):
        raise DeviceUnavailable()
    if code or info.get(b"progress") != b"end" or frames < 1 or errors:
        raise ValueError("解码失败或无有效输出")
    elapsed = int(info.get(b"out_time_us", 0)) / 1e6
    if elapsed < duration - min(duration * .1, 2 if start is None else .5):
        raise ValueError("解码不完整")
    if fps > 0 and frames < fps * duration * (.98 if start is None else .7):
        raise ValueError("解码帧数不足")
    return frames


def profile_path():
    return settings()[2] / "av1-decode-profile.json"


def _known_profiles(environment):
    """Keep a bounded set of settings for the current decoder environment only."""
    try:
        state = json.loads(profile_path().read_bytes())
    except (OSError, ValueError):
        return []
    if not isinstance(state, dict):
        return []
    if set(state) == {"profile"}:
        # The previous single signature already includes the environment.
        values = [state["profile"]]
    elif state.get("environment") == environment:
        values = state.get("profiles")
    else:
        return []
    if not isinstance(values, list) or len(values) > 8:
        return []
    return [key for key in values if isinstance(key, str) and len(key) == 64]


def trusted(profile):
    environment, signature = profile
    return signature in _known_profiles(environment)


def remember(profile):
    environment, signature = profile
    recent = [p for p in _known_profiles(environment) if p != signature]
    dest = profile_path()
    temp = dest.with_name("." + uuid4().hex)
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump({"environment": environment, "profiles": [signature, *recent[:7]]}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


def inspect_av1(path, job_profile, report):
    try:
        duration, fps = media_clock(path)
    except (KeyError, TypeError, subprocess.CalledProcessError) as exc:
        raise ValueError("媒体结构异常") from exc
    engines, fallback, driver = devices()
    profile = (fingerprint([POLICY, driver]), fingerprint([POLICY, job_profile, driver]))
    segments = windows(duration)
    reason = ""
    engine = "cpu"
    samples = []
    for engine in [*engines, "cpu"]:
        report(mode="sample", decoder=engine, progress=0, fallback=fallback)
        try:
            for start, length in segments:
                frames = decode(path, length, fps, engine, start)
                samples.append(dict(start=start, duration=length, frames=frames))
                report(progress=round(len(samples) / len(segments), 3))
        except DeviceUnavailable:
            if not samples and engine != "cpu":
                fallback = "unavailable"
                continue
            reason = "sample_error"
        except (ValueError, subprocess.TimeoutExpired):
            reason = "sample_error"
        break
    if not reason and not trusted(profile):
        reason = "new_profile"
    if not reason and fps <= 0:
        reason = "unknown_fps"
    report(samples=samples, sample_decoder=engine, reason=reason)
    if reason:
        report(mode="full", decoder="cpu", progress=0)
        frames = decode(path, duration, fps, progress=lambda n: report(progress=round(n, 3)))
        report(frames=frames)
        return profile
    return None
