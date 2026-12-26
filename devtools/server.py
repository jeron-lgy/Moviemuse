"""Loopback-only development server. Parent closes stdin to request a clean exit."""
from __future__ import annotations

import os
import sys
import threading


def local_connections(event, args):
    if event == "socket.connect":
        address = args[1]
        host = address[0] if isinstance(address, tuple) else None
    elif event == "socket.getaddrinfo":
        host = args[0]
    else:
        return
    if host not in (None, "127.0.0.1", "::1", "localhost"):
        raise PermissionError("本地开发模式禁止连接外部地址")


def main():
    import uvicorn
    from .process_control import wait_for_parent

    sys.addaudithook(local_connections)
    server = uvicorn.Server(uvicorn.Config(
        "app.main:app", host="127.0.0.1", port=int(os.environ["PORT"]),
        access_log=False, proxy_headers=False,
    ))

    def shutdown():
        wait_for_parent()
        server.should_exit = True

    threading.Thread(target=shutdown, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
