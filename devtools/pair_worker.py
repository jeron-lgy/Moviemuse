"""One development Worker, separate loopback management and authenticated LAN access."""
import os
import secrets
import socket
import sys
import threading
from contextlib import ExitStack

from .process_control import wait_for_parent
from .unraid_link import CONSOLE_HOST, WORKER_HOST, connections


def allowed_request(host, path, key, token):
    if host == "127.0.0.1":
        return True
    return (host == CONSOLE_HOST and bool(token) and key.isascii() and secrets.compare_digest(key, token)
            and path.startswith(("/api/subtitle/", "/api/transcode/", "/api/compute/")))


def main():
    import uvicorn
    from starlette.responses import Response

    sys.addaudithook(connections((CONSOLE_HOST, 18197)))
    if os.environ.get("MOVIEMUSE_INSTANCE_ID") == "unraid-dev-worker":
        from .unraid_link import MEDIA, STANDARD_INPUT, STANDARD_OUTPUT
        os.environ["COMPUTE_ALLOWED_MEDIA_DIRS"] = ";".join((MEDIA, STANDARD_INPUT, STANDARD_OUTPUT))
    from app.shared.subtitle_service import add_nvidia_dll_dirs
    add_nvidia_dll_dirs()
    from app.main import app
    from app.shared.runtime import frontend_api_token

    token = frontend_api_token()
    if not token or os.environ.get("MOVIEMUSE_INSTANCE_ID") != "unraid-dev-worker":
        raise RuntimeError("缺少开发 Worker 配对信息")

    @app.middleware("http")
    async def restrict(request, call_next):
        if not allowed_request(request.client.host, request.url.path, request.headers.get("x-api-key", ""), token):
            return Response(status_code=403)
        return await call_next(request)

    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, access_log=False))

    def stop():
        wait_for_parent()
        server.should_exit = True

    with ExitStack() as stack:
        sockets = []
        for host in ("127.0.0.1", WORKER_HOST):
            sock = stack.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, 18198))
            sockets.append(sock)
        threading.Thread(target=stop, daemon=True).start()
        server.run(sockets=sockets)


if __name__ == "__main__":
    main()
