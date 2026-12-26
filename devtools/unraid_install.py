"""Run in a short-lived offline container with only the dev source volume writable."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

TOOLS = ("__init__.py", "server.py", "scenarios.py", "activity.py", "unraid_server.py", "unraid_link.py",
         "pair_checks.py", "unraid_hosts.py")


def allowed(name):
    if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", name):
        return False
    if name in {"frontend/dist/.vite/manifest.json", "devtools/peers.json"}:
        return True
    if any(part.startswith((".", "secrets.", "local.")) for part in name.split("/")):
        return False
    return (
        (name.startswith("app/") and name.endswith(".py"))
        or (name.startswith("app/static/") and name.endswith(
            (".html", ".css", ".js", ".ico", ".png", ".webmanifest", ".svg")))
        or name in {"devtools/" + filename for filename in TOOLS}
        or name == "frontend/dist/index.html"
        or (name.startswith("frontend/dist/assets/") and name.endswith(
            (".js", ".css", ".png", ".svg", ".woff", ".woff2", ".webp", ".jpg", ".ico")))
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(files):
    return json.dumps(files, sort_keys=True, separators=(",", ":")).encode()


def preflight(folder):
    for path in folder.rglob("*.py"):
        compile(path.read_bytes(), str(path), "exec")
    subprocess.run([sys.executable, "-B", "-c", "import devtools.unraid_server, app.main"],
                   cwd=folder, timeout=40, check=True,
                   env=dict(os.environ, APP_DATA_DIR="/tmp/preflight", MEDIA_DIRS="/tmp/media",
                            TRASH_DIR="/tmp/trash"))


def install(root, stream, previous, target):
    active = root / "active"
    current = active.read_text().strip() if active.exists() else ""
    if current != previous or not re.fullmatch("[a-f0-9]{64}", target) or (
            previous and not re.fullmatch("[a-f0-9]{64}", previous)):
        raise ValueError("开发版本已变化，请重新同步")
    versions = root / "versions"
    versions.mkdir(exist_ok=True)
    destination = versions / target
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        with tarfile.open(fileobj=stream, mode="r|gz") as archive:
            for item in archive:
                if not item.isreg() or not (item.name == "manifest.json" or allowed(item.name)):
                    raise ValueError("非法同步路径")
                path = stage / item.name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as out:
                    shutil.copyfileobj(archive.extractfile(item), out)
        manifest = (stage / "manifest.json").read_bytes()
        if digest(manifest) != target:
            raise ValueError("同步清单校验失败")
        files = json.loads(manifest)
        if not all(allowed(name) for name in files) or not {
                "app/main.py", "frontend/dist/index.html", "devtools/unraid_server.py"} <= files.keys():
            raise ValueError("同步清单不完整")
        if any(p.relative_to(stage).as_posix() not in files and p.name != "manifest.json"
               for p in stage.rglob("*") if p.is_file()):
            raise ValueError("存在清单外文件")
        for name, expected in files.items():
            path = stage / name
            if not path.exists() and previous:
                path.parent.mkdir(parents=True, exist_ok=True)
                old = versions / previous / name
                try:
                    os.link(old, path)
                except OSError:
                    shutil.copyfile(old, path)
            if digest(path.read_bytes()) != expected or (
                    destination.exists() and digest((destination / name).read_bytes()) != expected):
                raise ValueError("文件校验失败 " + name)
        preflight(stage)
        if not destination.exists():
            stage.rename(destination)
        pointer = Path(tmp) / "next"
        pointer.write_text(target)
        os.replace(pointer, active)


if __name__ == "__main__":
    install(Path("/src"), sys.stdin.buffer, *sys.argv[1:])
