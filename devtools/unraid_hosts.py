"""Only the four IPv4 addresses needed by the isolated development pair."""
import json
import os
from ipaddress import IPv4Address
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCAL = HERE.parent / "local.unraid.json"
INSTALLED = HERE / "peers.json"
EXAMPLES = {"console": "192.0.2.9", "worker": "192.0.2.46", "qb": "192.0.2.7", "proxy": "192.0.2.20"}


def read_hosts(path: Path) -> dict[str, str]:
    if not path.exists():
        return EXAMPLES.copy()
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict) or values.keys() != EXAMPLES.keys():
        raise ValueError("开发地址配置只能包含 console、worker、qb 和 proxy 四个 IP")
    hosts = {}
    for name, value in values.items():
        ip = IPv4Address(str(value))
        if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
            raise ValueError(f"请核对 {name} 的开发局域网地址")
        hosts[name] = str(ip)
    return hosts


HOSTS = read_hosts(INSTALLED if INSTALLED.is_file() else LOCAL)
CONSOLE_HOST = HOSTS["console"]
WORKER_HOST = HOSTS["worker"]


def configure_trial():
    """Set the trial downloader before the development entry point loads the app."""
    os.environ["MOVIEMUSE_DEV_QB_HOST"] = HOSTS["qb"]
