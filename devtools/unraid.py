"""Build controller assets locally and synchronize verified changes to one Unraid sandbox."""
import argparse
import io
import json
import shlex
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import httpx
from filelock import FileLock, Timeout

from .launcher import clean_environment
from .unraid_hosts import CONSOLE_HOST, HOSTS, LOCAL
from .unraid_install import TOOLS, allowed, digest, encode

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
CACHE = ROOT / "data/unraid-dev"
URL = f"http://{CONSOLE_HOST}:18197"
# Hash the pinned development image inputs, independent of checkout depth and CRLF.
DEPS = {
    "deploy/unraid-frontend/requirements.txt": "35b00b9c4c9dc1ce1980d881f0835803eb1225d970c7f4d98a08850f6c5c9f8c",
    "deploy/unraid-frontend/Dockerfile": "edcb5d8e9093cbb5793a1c438d603fe7ebb6743f8dc637aeb1361574994ef3ab",
}
REFRESH = b"""<script>
let devVersion
async function checkDevVersion() {
  if (!document.title.startsWith('[DEV] ')) document.title = '[DEV] ' + document.title
  try {
    const {version} = await (await fetch('/__dev_version', {cache:'no-store'})).json()
    if (devVersion && devVersion !== version) location.reload()
    devVersion = version
  } catch {}
}
checkDevVersion()
setInterval(checkDevVersion, 2000)
</script>"""


def sources():
    names = subprocess.check_output([
        "git", "ls-files", "-z", "-co", "--exclude-standard", "--", "app", "frontend/src",
        "frontend/index.html", "frontend/package*.json", "frontend/vite.config.js", "frontend/public",
    ], cwd=ROOT).decode().split("\0")
    names.extend("devtools/" + filename for filename in TOOLS)
    files = {}
    for name in names:
        path = ROOT / name
        if not name or not path.is_file() or not (allowed(name) or name.startswith("frontend/")):
            continue
        if path.resolve() != path:
            raise ValueError("不允许同步链接 " + name)
        files[name] = path.read_bytes()
    files["devtools/peers.json"] = encode(HOSTS)
    return files


def hashes(files):
    return {name: digest(data) for name, data in files.items()}


def build_ui(key):
    for pattern in (".env", ".env.local", ".env.production", ".env.production.local"):
        if (FRONTEND / pattern).exists():
            raise ValueError("请隔离本机前端环境文件，避免打入开发包 " + pattern)
    cache = CACHE / "ui" / key
    if not cache.exists():
        print("正在本机构建控制端前端…")
        cache.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache.parent) as tmp:
            output = Path(tmp) / "dist"
            subprocess.run(["node", "node_modules/vite/bin/vite.js", "build", "--outDir",
                            str(output), "--logLevel", "error"], cwd=FRONTEND, check=True,
                           env=clean_environment())
            if not (output / "index.html").is_file():
                raise ValueError("前端构建无入口文件")
            output.rename(cache)
    result = {}
    for path in cache.rglob("*"):
        if path.is_file():
            name = "frontend/dist/" + path.relative_to(cache).as_posix()
            if not allowed(name) or path.resolve() != path:
                raise ValueError("不支持的构建产物 " + name)
            result[name] = path.read_bytes()
    index = "frontend/dist/index.html"
    result[index] = result[index].replace(b"</body>", REFRESH + b"</body>")
    return result


def bundle(inputs):
    if any(digest((ROOT / path).read_bytes().replace(b"\r\n", b"\n")) != expected
           for path, expected in DEPS.items()):
        raise ValueError("镜像依赖已变更，需先构建并核对新的开发基础镜像")
    ui = {k: v for k, v in inputs.items() if k.startswith("frontend/")}
    files = {k: v for k, v in inputs.items() if k not in ui}
    files.update(build_ui(digest(encode(hashes(ui)))))
    if sources() != inputs:
        raise ValueError("构建期间源码有变化，跳过本次同步")
    return files


def delta(files, previous):
    manifest = hashes(files)
    changed = {k: v for k, v in files.items() if previous.get(k) != manifest[k]}
    if manifest == previous:
        return b""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz", compresslevel=3) as archive:
        for name, data in {**changed, "manifest.json": encode(manifest)}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def remote(action, previous="", target="", payload=b""):
    if action not in {"read", "apply", "login", "share", "link", "resident"}:
        raise ValueError("未知的开发操作")
    if not LOCAL.is_file():
        raise ValueError("实机联调需要配置 local.unraid.json，详见 docs/deployment/UNRAID_DEV.md")
    script = (ROOT / "devtools/unraid_dev.sh").read_text(encoding="utf-8").replace("@CONSOLE_HOST@", CONSOLE_HOST)
    installer = (ROOT / "devtools/unraid_install.py").read_text(encoding="utf-8") if action == "apply" and payload else ""
    script = f"action={action}\nprevious={shlex.quote(previous)}\ntarget={shlex.quote(target)}\n" + script.replace(
        "@INSTALLER@", shlex.quote(installer))
    proc = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "unraid",
                           "bash -c " + shlex.quote(script)], input=payload, stdout=subprocess.PIPE,
                          timeout=120)
    if proc.returncode:
        raise RuntimeError("Unraid 开发环境检查或同步失败，详见上方错误")
    return proc.stdout


def verify(target, *, reconnect=False):
    with httpx.Client(base_url=URL, trust_env=False, timeout=3) as client:
        for attempt in range(60):
            try:
                state = client.get("/__dev_version").raise_for_status().json()
                if state["version"] == target and client.get("/health").json()["status"] == "ok":
                    print(f"已就绪 {target[:12]}  {URL}/")
                    return
                if (reconnect and state.get("pending") and state.get("resident") and state.get("busy")
                        and client.get("/health").json()["status"] == "ok"):
                    # An offline worker may itself be the reason the controller cannot
                    # reload. SSH pairing uses the installed revision and verifies the peer.
                    print("常驻控制端等待在途任务，先恢复原 Worker 连接，再等待空闲切换。")
                    return
                if state.get("pending") and attempt == 8:
                    print("新版本已送达，等待开发任务空闲后切换…")
            except httpx.HTTPError:
                pass
            time.sleep(1)
    raise RuntimeError("尚未确认新版本就绪，请检查开发任务或 ssh unraid docker logs --tail 60 moviemuse-dev")


def sync(inputs, dry_run=False, *, reconnect=False):
    files = bundle(inputs)
    manifest = hashes(files)
    target = digest(encode(manifest))
    if dry_run:
        print(f"仅本地检查，{len(files)} 个文件，版本 {target[:12]}")
        return
    previous = json.loads(remote("read"))
    payload = delta(files, previous)
    changed = sum(previous.get(k) != value for k, value in manifest.items())
    print(f"新增或变化 {changed}，移出 {len(previous.keys() - manifest.keys())}，增量包 {len(payload)} 字节")
    remote("apply", digest(encode(previous)) if previous else "", target, payload)
    verify(target, reconnect=reconnect)


def watch(last=None, tick=None):
    print("监听本机控制端源码，Ctrl+C 停止监听，开发容器继续运行。")
    while True:
        if tick and not tick(last):
            return
        try:
            inputs = sources()
            if inputs != last:
                time.sleep(.6)
                if inputs != sources():
                    continue
                sync(inputs)
                last = inputs
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"同步失败，稍后重试。{error}")
            time.sleep(12)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--watch", action="store_true")
    group.add_argument("--login", action="store_true", help="只在当前窗口显示开发环境初始账号")
    group.add_argument("--dry-run", action="store_true", help="只做本地构建检查，不连接 Unraid")
    args = parser.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        if args.login:
            print(remote("login").decode("utf-8"))
            return
        with FileLock(str(CACHE / "sync.lock"), timeout=0):
            if args.watch:
                watch()
            else:
                sync(sources(), args.dry_run)
    except Timeout:
        raise SystemExit("另一个同步或监听窗口正在运行")
    except KeyboardInterrupt:
        print("已停止本地同步")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
