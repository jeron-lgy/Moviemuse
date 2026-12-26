"""Run one fresh synthetic clip through the paired development environment."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

import httpx
from filelock import FileLock, Timeout

from .unraid_link import MEDIA
from .unraid_pair import API, ROOT, WORKER_DATA, busy, link, probe

SPEECH = """
Add-Type -AssemblyName System.Speech
$ErrorActionPreference = 'Stop'
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female,
        [System.Speech.Synthesis.VoiceAge]::Adult, 0, [Globalization.CultureInfo]::GetCultureInfo('en-US'))
    $voice.SetOutputToWaveFile((Join-Path (Get-Location) 'speech.wav'))
    $voice.Rate = -1
    $voice.Speak('The morning train leaves the station at nine. Please bring a blue jacket and a bottle of water. We will walk along the river after lunch. The last bus returns to the city before sunset.')
} finally { $voice.Dispose() }
"""


def make_sample(folder, number):
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SPEECH],
                   cwd=folder, timeout=30, check=True)
    path = folder / (number + ".mp4")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi", "-i",
                    "testsrc2=size=1280x720:rate=24", "-i", str(folder / "speech.wav"),
                    "-af", "adelay=700:all=1,apad=pad_dur=1", "-shortest", "-t", "45",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(path)], timeout=90, check=True)
    shared = Path(MEDIA) / "input" / path.name
    with path.open("rb") as source, shared.open("xb") as target:
        shutil.copyfileobj(source, target)
    if checksum(path) != checksum(shared):
        raise RuntimeError("共享样片校验失败")
    return shared


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_video(path):
    result = subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_entries",
        "stream=codec_type,codec_name,width,height,nb_frames:format=duration", str(path)], timeout=40)
    info = json.loads(result)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    return dict(codec=video["codec_name"], audio=audio["codec_name"], frames=int(video["nb_frames"]),
                size=[video["width"], video["height"]], duration=float(info["format"]["duration"]))


def resolve_output(output, number):
    path = PurePosixPath(output)
    if (not re.fullmatch("MMDEV-[0-9]{12}", number)
            or path != PurePosixPath("/sandbox/output") / number / (number + ".mp4")):
        raise ValueError("成品路径与本次开发样片不匹配")
    return Path(MEDIA).joinpath(*path.relative_to("/sandbox").parts)


def subtitles(path, duration):
    from app.shared.subtitle_service import parse_subtitle_timestamp
    text = path.read_text(encoding="utf-8-sig")
    times = [tuple(parse_subtitle_timestamp(part) for part in line.split(" --> "))
             for line in text.splitlines() if " --> " in line]
    if (not times or not re.search(r"[\u4e00-\u9fff]", text) or
            not all(0 <= start < end <= duration + .25 for start, end in times)):
        raise ValueError("缺少有效中文字幕或时间轴超出视频范围")
    return times


def verify(result, number, shared, original):
    if (result["status"] != "completed" or not result["subtitle"] or result["versions"] != 1
            or result["error"] or result["codec"] != "av1" or result["events"].count("sent_to_worker") != 1
            or not result["callback"] or result["events"].count("worker_done") != 1
            or result["worker"] != (WORKER_DATA / "worker-id").read_text().strip()):
        raise RuntimeError("回调、字幕或版本验收失败，请核对联调记录")
    output = resolve_output(result["output"], number)
    before, after = inspect_video(original), inspect_video(output)
    if (before["codec"] != "h264" or after["codec"] != "av1" or after["audio"] != "aac"
            or any(before[k] != after[k] for k in ("size", "frames"))
            or abs(before["duration"] - after["duration"]) > .25 or checksum(shared) != checksum(original)):
        raise RuntimeError("源文件或视频成品校验失败")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                    "-f", "null", "-"], check=True, timeout=120)
    srt = output.with_suffix(".zh-CN.srt")
    vtt = srt.with_suffix(".vtt")
    cues = subtitles(srt, after["duration"])
    if cues != subtitles(vtt, after["duration"]):
        raise RuntimeError("SRT 和 VTT 时间轴不匹配")
    return dict(source=before, product=after, sha256=checksum(output), cues=len(cues), srt=srt.name, vtt=vtt.name)


def regression(number, config, identity):
    def check(case, sample, key=""):
        return link("regression", case=case, number=sample, id=key,
                    token=config["subtitle_api_token"], worker_id=identity)

    conflict = datetime.now().strftime("MMDEV-%y%m%d%H%M%S")
    if conflict == number:
        time.sleep(1)
        conflict = datetime.now().strftime("MMDEV-%y%m%d%H%M%S")
    connections = check("links", conflict)
    if connections["conflict_retry_offered"] or connections["dispatched"]:
        raise RuntimeError("同番号任务的可用操作与实际保护不一致")
    print("多来源绑定和重复派发保护通过", conflict)
    task = check("race", number)
    outcomes = [item[0] for item in task["responses"]]
    if outcomes.count("sent_to_worker") != 1 or outcomes.count("skipped") != 5:
        raise RuntimeError(f"六次并发请求的回执异常 {outcomes}")
    print("六次并发请求中只有一次派发，五次跳过")
    return {**task, "status": "sent_to_worker", "conflict": conflict}


def run(*, check_races=False):
    if busy():
        raise RuntimeError("请先启动双端联调，并等待开发任务空闲")
    probe()
    with httpx.Client(trust_env=False, timeout=45) as client:
        status = client.post(API + "/api/worker/readiness/scan", json={}).raise_for_status().json()
        failed = [c["id"] for c in status["checks"] if c["status"] != "pass"]
        if failed:
            raise RuntimeError("未通过就绪检查 " + ", ".join(failed))
    number = datetime.now().strftime("MMDEV-%y%m%d%H%M%S")
    folder = ROOT / "runs" / number
    folder.mkdir(parents=True)
    print("生成合成样片", number, folder)
    shared = make_sample(folder, number)
    config = json.loads((WORKER_DATA / "compute_settings.json").read_bytes())
    identity = (WORKER_DATA / "worker-id").read_text().strip()
    if check_races:
        task = regression(number, config, identity)
    else:
        task = link("run", number=number, token=config["subtitle_api_token"], worker_id=identity)
    print("任务", task["id"], task["status"])
    deadline = time.monotonic() + 600
    previous = None
    while time.monotonic() < deadline:
        result = link("result", number=number, id=task["id"])
        report = dict(task=task["id"], number=number, **result)
        if check_races:
            report.update(conflict=task["conflict"], responses=task["responses"])
        log = folder / "result.json"
        log.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if result["status"] != previous:
            print(result["status"], result["error"])
            previous = result["status"]
        if previous == "completed":
            report["verification"] = verify(result, number, shared, folder / shared.name)
            log.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print("验收通过", report["verification"], log)
            return
        if previous in {"failed", "conflict", "cancelled", "waiting_worker", "ready_to_run", "waiting_input"}:
            raise RuntimeError(f"任务未完成，请查看 {log} 和控制端任务详情")
        time.sleep(3)
    raise RuntimeError("验收超时，开发任务仍保留，未重试或取消")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--regression", action="store_true", help="附加多来源绑定和并发派发回归")
    args = parser.parse_args()
    try:
        with FileLock(str(ROOT / "sample.lock"), timeout=0):
            run(check_races=args.regression)
    except Timeout:
        sys.exit("已有联调样片在运行")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, httpx.HTTPError) as exc:
        sys.exit(str(exc))
