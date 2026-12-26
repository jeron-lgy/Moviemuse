"""Supervise the local Windows part of the Unraid development pair."""
import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import httpx
from filelock import FileLock, Timeout

from . import launcher, unraid
from .activity import jobs_busy
from .unraid_link import CONSOLE, MEDIA, MODEL, OLLAMA, WORKER_HOST, compute_config

ROOT = unraid.CACHE / "pair"
WORKER_DATA = ROOT / "worker"
UI = "http://127.0.0.1:5175"
API = "http://127.0.0.1:18198"
PORTS = {"worker": 18198, "worker-ui": 5175, "ollama": 18199}
STOP = ROOT / "stop.request"


def link(action, **kwargs):
    response = unraid.remote("link", payload=json.dumps(dict(action=action, **kwargs)).encode())
    return json.loads(response.splitlines()[-1])


def install_model():
    target = WORKER_DATA / "whisper-models/small"
    files = ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
    if all((target / name).is_file() for name in files):
        return
    cache = Path.home() / ".cache/huggingface/hub/models--Systran--faster-whisper-small/snapshots"
    source = next((p for p in cache.glob("*") if all((p / name).is_file() for name in files)), None)
    if not source:
        raise RuntimeError("需要本机已缓存的 Systran faster-whisper-small 模型")
    target.mkdir(exist_ok=True, parents=True)
    for name in files:
        temp = target / (name + ".partial")
        shutil.copyfile(source / name, temp)
        temp.replace(target / name)


def pair():
    from app.shared.subtitle_service import load_compute_config, save_compute_config
    unraid.remote("share")
    for folder in ("input", "output", "trash"):
        if not (Path(MEDIA) / folder).is_dir():
            raise RuntimeError("无法访问开发共享 " + MEDIA)
    old = load_compute_config(WORKER_DATA)
    token = old.get("subtitle_api_token") or secrets.token_urlsafe(32)
    config = compute_config(token, True)
    if any(old.get(k) != value for k, value in config.items()):
        save_compute_config(WORKER_DATA, config)
    link("pair", token=token)


def start(name):
    env = launcher.clean_environment()
    if name == "ollama":
        args, cwd = ["ollama", "serve"], ROOT
        env.update(OLLAMA_HOST=OLLAMA, OLLAMA_NO_CLOUD="1", OLLAMA_NUM_PARALLEL="1",
                   OLLAMA_MODELS=str(Path.home() / ".ollama/models"), OLLAMA_KEEP_ALIVE="30s")
    else:
        args, cwd, env = launcher.command(name, ROOT, {**PORTS, "console": 18197})
        if name == "worker":
            args[-1] = "devtools.pair_worker"
            env.update(MOVIEMUSE_INSTANCE_ID="unraid-dev-worker", MEDIA_DIRS=MEDIA,
                       COMPUTE_ALLOWED_MEDIA_DIRS=MEDIA, TRASH_DIR=MEDIA + r"\trash",
                       POSTPROCESS_DOWNLOAD_DIR=MEDIA + r"\input", POSTPROCESS_OUTPUT_DIR=MEDIA + r"\output")
    log_path = ROOT / (name + ".log")
    with log_path.open("ab") as log:
        return subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)


def ready(name, proc):
    url = {"worker": API + "/health", "worker-ui": UI, "ollama": OLLAMA + "/api/tags"}[name]
    with httpx.Client(trust_env=False, timeout=2) as client:
        for _ in range(100):
            if proc.poll() is not None:
                break
            try:
                result = client.get(url)
                if result.is_success:
                    if name == "ollama" and MODEL not in {m["name"] for m in result.json()["models"]}:
                        raise RuntimeError(f"缺少本机 Ollama 模型 {MODEL}")
                    return
            except httpx.HTTPError:
                pass
            time.sleep(.3)
    raise RuntimeError(f"{name} 启动失败，请查看 {ROOT / (name + '.log')}")


def probe(configure=False):
    device = (WORKER_DATA / "worker-id").read_text().strip()
    info = link("configure" if configure else "probe", worker_id=device)
    if (not info.get("online") or info.get("worker_id") != device
            or info.get("protocol_mode") != "negotiated" or info.get("compute_enabled") is False):
        raise RuntimeError("控制端未能确认开发 Worker 身份或可用状态")
    print("已通过控制端核对 Worker 身份及协议。", flush=True)


def worker_sources(files):
    return {k: v for k, v in files.items()
            if k.endswith(".py") and not k.startswith(("app/controller/", "devtools/unraid_server.",
                                                       "devtools/pair_checks."))}


def busy():
    if jobs_busy(None, WORKER_DATA):
        return True
    try:
        response = httpx.get(CONSOLE + "/__dev_version", timeout=3, trust_env=False).raise_for_status()
        return response.json().get("busy", True)
    except (httpx.HTTPError, ValueError):
        return True


def serve(browser):
    from . import trial_transfer
    launcher.check_ports(PORTS)
    with socket.socket() as sock:
        sock.bind((WORKER_HOST, 18198))
    STOP.unlink(missing_ok=True)
    initial = unraid.sources()
    unraid.sync(initial, reconnect=True)
    install_model()
    pair()
    processes = {}
    active = worker_sources(initial)
    stopping = False
    last_restart = None
    transfer = None

    def launch(name):
        processes[name] = start(name)
        ready(name, processes[name])

    def tick(current):
        nonlocal active, stopping, last_restart
        stopping = stopping or STOP.exists() or launcher.keypress() == "q"
        for name, proc in processes.items():
            if proc.poll() is not None:
                if name == "worker" and not stopping:
                    now = time.monotonic()
                    if last_restart is None or now - last_restart >= 60:
                        last_restart = now
                        print("开发 Worker 意外退出，恢复原设备并核对任务，不自动重试。")
                        launcher.stop(proc)
                        launch("worker")
                        probe()
                        continue
                raise RuntimeError(f"{name} 已退出，请查看 {ROOT / (name + '.log')}")
        wanted = worker_sources(current)
        if not stopping and wanted == active:
            return True
        if busy() or (transfer and transfer[1].is_set()):
            print("等待开发任务完成…")
            return True
        if stopping:
            STOP.unlink(missing_ok=True)
            return False
        print("正在热重载 Windows Worker…")
        launcher.stop(processes.pop("worker"))
        launch("worker")
        probe()
        active = wanted
        return True

    try:
        for name in ("ollama", "worker", "worker-ui"):
            launch(name)
        probe(configure=True)
        transfer = trial_transfer.start(link)
        print("Unraid", CONSOLE, "  Windows Worker", UI, "  日志", ROOT)
        print("按 Q 等待任务完成后退出。")
        if browser:
            for url in (CONSOLE, UI):
                webbrowser.open_new_tab(url)
        unraid.watch(initial, tick)
    finally:
        if transfer:
            transfer[0].set()
            transfer[2].join()
        for name, proc in reversed(processes.items()):
            if name == "ollama" and proc.poll() is None:
                proc.terminate()
            launcher.stop(proc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        raise SystemExit("请在 Windows 开发机启动")
    ROOT.mkdir(parents=True, exist_ok=True)
    if args.stop:
        STOP.touch()
        print("已请求在空闲时关闭开发 Worker、Vite、Ollama 和同步监听。")
        return
    try:
        with FileLock(str(unraid.CACHE / "sync.lock"), timeout=0):
            serve(not args.no_browser)
    except Timeout:
        probe()
        print("双端开发已在运行。")
        if not args.no_browser:
            for url in (CONSOLE, UI):
                webbrowser.open_new_tab(url)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已停止本地联调进程，Unraid 开发容器继续运行。")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
