"""Run both MovieMuse roles from source and both Vite servers under one supervisor."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import httpx
from filelock import FileLock, Timeout

from .activity import jobs_busy
from .scenarios import SCENARIOS, configure_pair, create

PROJECT = Path(__file__).resolve().parents[1]
FRONTEND = PROJECT / "frontend"
ROOT = PROJECT / "data" / "local-dev"
HOST = "127.0.0.1"
ROLES = ("worker", "console")
DEFAULTS = {"console": 18180, "worker": 18181, "ui": 5173, "worker-ui": 5174}


def url(port):
    return f"http://{HOST}:{port}"


def clean_environment():
    # Do not inherit a deployment's paths, endpoints, proxy, credentials or upgrade approval.
    keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP", "TMPDIR",
            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME", "PROGRAMFILES", "PROGRAMDATA",
            "LANG", "LC_ALL", "CUDA_PATH", "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE"}
    return {key: val for key, val in os.environ.items() if key.upper() in keep} | {
        "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "HF_HUB_OFFLINE": "1",
        "APP_DATA_DIR": str(ROOT / "bootstrap"), "NO_PROXY": "*",
    }


def check_ports(ports):
    if len(set(ports.values())) != len(ports) or any(not 1024 <= p <= 65535 for p in ports.values()):
        raise ValueError("四个端口须互不相同，范围 1024–65535")
    for name, port in ports.items():
        with socket.socket() as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((HOST, port))
            except OSError as exc:
                raise RuntimeError(f"{name} 端口 {port} 不可用，请用 --{name}-port 指定其他端口") from exc


def existing(root, name):
    if not re.fullmatch(r"\d{8}-\d{6}-[a-z]+-[0-9a-f]{6}", name):
        raise ValueError("无效的场景副本编号")
    run = root / name
    for path in (run, run / "console", run / "worker", run / "media", run / "trash"):
        if path.resolve() != path or not path.is_dir():
            raise ValueError(f"场景目录缺失或重定向：{path}")
    info = json.loads((run / "scenario.json").read_text(encoding="utf-8"))
    if info.get("format") != 1 or info.get("scenario") not in SCENARIOS:
        raise ValueError("场景清单无效")
    return run


def select(root, restore=None, use=None):
    current = root / "current.txt"
    if restore is None and use is None and current.is_file():
        use = current.read_text(encoding="utf-8").strip()
    run = existing(root, use) if use is not None else create(root, restore or "demo")
    # Switch only after fixture generation succeeds. Previous versions stay intact.
    tmp = root / "current.tmp"
    tmp.write_text(run.name, encoding="utf-8")
    tmp.replace(current)
    return run


def busy(run):
    return jobs_busy(run / "console", run / "worker")


def affected(paths):
    roles = set()
    for path in paths:
        if path.suffix != ".py":
            continue
        if path.parts[0] == "worker":
            roles.add("worker")
        elif path.parts[0] == "controller":
            roles.add("console")
        else:
            roles.update(ROLES)
    return roles


def sources():
    files = {}
    for path in (PROJECT / "app").rglob("*.py"):
        try:
            files[path.relative_to(PROJECT / "app")] = path.stat().st_mtime_ns
        except FileNotFoundError:
            pass
    return files


def command(name, run, ports):
    env = clean_environment()
    if name in ROLES:
        env.update({
            "COMPUTE_NODE_ONLY": "1" if name == "worker" else "0",
            "PORT": str(ports[name]), "APP_DATA_DIR": str(run / name),
            "MEDIA_DIRS": str(run / "media"), "TRASH_DIR": str(run / "trash"),
            "UNRAID_MOUNT_ROOT": str(run / "unused-unraid"),
            "POSTPROCESS_DOWNLOAD_DIR": str(run / "media/input"),
            "POSTPROCESS_OUTPUT_DIR": str(run / "media/output"),
            "MOVIEMUSE_INSTANCE_ID": "local-dev-" + name,
        })
        if name == "console":
            env["MOVIEMUSE_DEV_LOOPBACK_PAIR"] = f"{url(ports['console'])},{url(ports['worker'])}"
        return [sys.executable, "-B", "-m", "devtools.server"], PROJECT, env
    env.update(MOVIEMUSE_DEV_CONSOLE_PORT=str(ports["console"]),
               MOVIEMUSE_DEV_WORKER_PORT=str(ports["worker"]))
    config = "vite.worker.config.js" if name == "worker-ui" else "vite.config.js"
    return ["node", "local-dev.mjs", config, str(ports[name])], FRONTEND, env


def stop(proc):
    if not proc.stdin.closed:
        proc.stdin.close()
    if proc.poll() is not None:
        return
    try:
        proc.wait(timeout=16)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=5)


def keypress():
    if os.name == "nt" and sys.stdin.isatty():
        import msvcrt
        if msvcrt.kbhit():
            return msvcrt.getwch().lower()
    return ""


def serve(run, ports, *, reload=True, browser=True):
    processes = {}
    logs = run / "logs"
    logs.mkdir(exist_ok=True)

    def start(name):
        args, cwd, env = command(name, run, ports)
        with (logs / f"{name}.log").open("ab") as log:
            processes[name] = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )

    def wait_ready(names):
        pending = set(names)
        deadline = time.monotonic() + 45
        with httpx.Client(trust_env=False, timeout=1) as client:
            while pending:
                for name in list(pending):
                    if processes[name].poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError(f"{name} 启动失败，查看 {logs / (name + '.log')}")
                    try:
                        path = "/health" if name in ROLES else "/"
                        if client.get(url(ports[name]) + path).status_code == 200:
                            pending.remove(name)
                    except httpx.HTTPError:
                        pass
                time.sleep(.15)

    try:
        last = sources()
        for name in ports:
            start(name)
        wait_ready(ports)
        print("控制台", url(ports["ui"]), "  Worker", url(ports["worker-ui"]))
        print("初始账号 admin，首次密码文件", run / "console/initial_admin_password.txt")
        print("日志", logs)
        print("Python 自动重载" if reload else "Python 重载关闭", "· Vue 热更新 · Ctrl+C 停止全部服务")
        if os.name == "nt":
            print("按 Q 退出，P 暂停或恢复重载，W 断开或重启 Worker，O 打开数据和日志目录")
        if browser:
            for name in ("ui", "worker-ui"):
                webbrowser.open_new_tab(url(ports[name]))
        pending = set()
        delayed = False
        invalid = set()
        while True:
            time.sleep(.6)
            key = keypress()
            if key == "q":
                break
            if key == "o":
                os.startfile(run)
            if key == "p":
                reload = not reload
                print("Python 重载已恢复" if reload else "Python 重载已暂停")
            if key == "w":
                if "worker" not in processes:
                    check_ports({"worker": ports["worker"]})
                    start("worker")
                    wait_ready(["worker"])
                    print("Worker 已重新上线。")
                elif busy(run):
                    print("还有任务运行或数据库繁忙，未断开 Worker。")
                else:
                    stop(processes.pop("worker"))
                    print("Worker 已下线。按 W 重新上线。")
            for name, proc in processes.items():
                if proc.poll() is not None:
                    raise RuntimeError(f"{name} 意外退出，查看 {logs / (name + '.log')}")
            if not reload:
                continue
            now = sources()
            if now != last:
                changed = {p for p in now.keys() | last.keys() if now.get(p) != last.get(p)}
                pending.update(affected(changed))
                # Keep the current processes usable while an edit is syntactically incomplete.
                for path in changed:
                    invalid.discard(path)
                    if path in now:
                        try:
                            compile((PROJECT / "app" / path).read_bytes(), str(path), "exec")
                        except (OSError, SyntaxError) as exc:
                            invalid.add(path)
                            print("暂缓重载，请修正", exc)
                last = now
                continue
            pending.intersection_update(processes)
            if not pending or invalid:
                continue
            if busy(run):
                if not delayed:
                    print("任务运行中或数据库繁忙，空闲后重载。")
                delayed = True
                continue
            print("重载", ", ".join(sorted(pending)))
            for name in pending:
                stop(processes[name])
                start(name)
            wait_ready(pending)
            print("重载完成")
            pending.clear()
            delayed = False
    finally:
        for proc in processes.values():
            proc.stdin.close()
        for proc in reversed(list(processes.values())):
            stop(proc)


def copies(root):
    current = root / "current.txt"
    active = current.read_text(encoding="utf-8").strip() if current.is_file() else ""
    names = [path.parent.name for path in sorted(root.glob("*/scenario.json"), reverse=True)]
    for index, name in enumerate(names, 1):
        print(index, "*" if name == active else " ", name)
    return names


def main():
    parser = argparse.ArgumentParser(description="MovieMuse 本机双端开发")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--restore", choices=SCENARIOS, help="从模板创建全新副本，保留原副本")
    group.add_argument("--use", metavar="ID", help="继续一个已有副本")
    group.add_argument("--list", action="store_true", help="列出可用副本")
    group.add_argument("--menu", action="store_true", help="选择恢复场景")
    parser.add_argument("--prepare-only", action="store_true", help="仅准备数据")
    parser.add_argument("--no-reload", action="store_true", help="关闭后端自动重载")
    parser.add_argument("--no-browser", action="store_true", help="不打开页面")
    for name, port in DEFAULTS.items():
        parser.add_argument(f"--{name}-port", type=int, default=port)
    args = parser.parse_args()
    ports = {k: vars(args)[k.replace("-", "_") + "_port"] for k in DEFAULTS}
    if ROOT.resolve() != ROOT or str(ROOT).startswith("\\\\"):
        raise ValueError("仅允许在本机项目的独立目录中启动")
    ROOT.mkdir(parents=True, exist_ok=True)
    if args.list:
        copies(ROOT)
        return
    if args.menu:
        print("恢复到新的副本，保留原数据。直接回车继续上次场景。")
        for index, description in enumerate(SCENARIOS.values(), 1):
            print(index, description)
        choice = input("选择编号，或按 H 切回历史副本 > ").strip()
        if choice.lower() == "h":
            names = copies(ROOT)
            if not names:
                raise ValueError("还没有可恢复的副本")
            choice = input("历史副本编号 > ").strip()
            if choice not in map(str, range(1, len(names) + 1)):
                raise ValueError("无效编号")
            args.use = names[int(choice) - 1]
        elif choice:
            if choice not in map(str, range(1, len(SCENARIOS) + 1)):
                raise ValueError("无效编号")
            args.restore = list(SCENARIOS)[int(choice) - 1]
    if not args.prepare_only:
        check_ports(ports)
        if not shutil.which("node") or not (FRONTEND / "node_modules/vite/bin/vite.js").is_file():
            raise RuntimeError("请安装 Node.js 并在 frontend 运行 npm ci")
    with FileLock(str(ROOT / "launcher.lock"), timeout=0):
        env = clean_environment()
        os.environ.clear()
        os.environ.update(env)
        run = select(ROOT, args.restore, args.use)
        print("当前场景", run)
        if args.prepare_only:
            return
        configure_pair(run, url(ports["console"]), url(ports["worker"]))
        serve(run, ports, reload=not args.no_reload, browser=not args.no_browser)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已停止本机开发环境。")
    except Timeout:
        sys.exit("开发环境已在运行，请停止后再切换场景。")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
