"""Dev-only controller entry point. Each interpreter uses one complete source tree."""
import json
import os
import re
import sys
import threading
from pathlib import Path
from uuid import uuid4

from .activity import jobs_busy
from .unraid_hosts import configure_trial
from .unraid_link import WORKER, WORKER_HOST, connections

ROOT = Path("/devsrc")
DATA = Path("/data")
UI = Path("/tmp/dev-ui")


def backend(revision):
    manifest = json.loads((ROOT / "versions" / revision / "manifest.json").read_bytes())
    return {k: v for k, v in manifest.items() if not k.startswith("frontend/")}


def switch_ui(revision):
    link = UI.with_suffix("." + uuid4().hex)
    link.symlink_to(ROOT / "versions" / revision / "frontend/dist")
    link.replace(UI)


def version_status(revision, preview, live, resident):
    # Older paired launchers start a Python process over SSH every 15 seconds
    # when trial_enabled is true. The resident queue owns all transfers itself.
    standard = resident.enabled()
    return {"version": revision, "subscription_preview": preview,
            "trial_enabled": live and not standard, "resident": standard,
            "automatic": resident.automatic(), "pending": (ROOT / "active").read_text() != revision,
            "busy": jobs_busy(DATA)}


def main():
    import uvicorn

    os.umask(0o007)
    configure_trial()
    preview = (DATA / ".subscription-preview").is_file()
    if preview:
        os.environ["MOVIEMUSE_SUBSCRIPTION_PREVIEW"] = "1"
    live = preview and (DATA / ".single-trial/state.json").is_file()
    sys.addaudithook(connections((WORKER_HOST, 18198), subscription_web=preview, trial=live))
    revision = Path.cwd().name
    code = backend(revision)
    fresh = not (DATA / "subscriptions.sqlite3").exists()
    from app.controller import auth, ui
    switch_ui(revision)
    ui.FRONTEND_DIST = UI
    from app.controller.upgrade import prepare_controller
    from app.main import app, controller_services, task_recovery, torrent_client, api_run_postprocess_task
    from app.controller.subscriptions import trial
    from app.controller.subscriptions import resident
    from app.controller.subscriptions.standard_queue import StandardQueue
    from app.main import subscription_schedule, download_av_from_mteam, acquisition
    from .scenarios import initialize

    # Cookies are scoped to the host, including other ports.
    auth.CONSOLE_SESSION_COOKIE = "moviemuse_dev_session"
    if fresh:
        if prepare_controller(DATA, controller_services) is not None:
            raise RuntimeError("开发环境意外进入升级保护")
        initialize(controller_services.subscriptions(), controller_services.postprocess(),
                   Path("/sandbox"), "demo")

    @app.get("/__dev_version", include_in_schema=False)
    def version():
        return version_status(revision, preview, live, resident)

    @app.middleware("http")
    async def record_callback(request, call_next):
        response = await call_next(request)
        if request.url.path.endswith("/worker-done"):
            print(f"[dev] {request.url.path} HTTP {response.status_code}", flush=True)
        return response

    server = uvicorn.Server(uvicorn.Config(
        app, host="0.0.0.0", port=18180, access_log=False, proxy_headers=False,
    ))
    stopped = threading.Event()
    reload_requested = threading.Event()
    queue = None
    if live and resident.enabled():
        queue = StandardQueue(controller_services, torrent_client, task_recovery.compute,
                              api_run_postprocess_task, download_av_from_mteam, subscription_schedule,
                              search=acquisition.search_mteam)
        queue.maintenance.register(app)

    def collect_results():
        # Reconcile existing work without running the scheduler or promoting waiting tasks.
        while not stopped.wait(3):
            if not server.started or server.should_exit or getattr(app.state, "upgrade_review", None):
                continue
            try:
                pending = ["sent_to_worker", "transcoding", "cancel_pending", "subtitle_processing"]
                if (task_recovery.compute.backend_url() == WORKER and
                        controller_services.postprocess().list_tasks(statuses=pending, limit=1)):
                    status = task_recovery.compute.status()
                    task_recovery.sync_worker(status)
                    task_recovery.poll_subtitles(status)
            except Exception as exc:
                print(f"[dev] result poll failed: {type(exc).__name__}", flush=True)

    def watch():
        nonlocal revision
        while not stopped.wait(1):
            try:
                target = (ROOT / "active").read_text()
            except OSError:
                continue
            if target == revision or not re.fullmatch("[a-f0-9]{64}", target):
                if queue:
                    queue.reload_pending = False
                continue
            if queue:
                queue.reload_pending = True
            if server.started and not server.should_exit and not jobs_busy(DATA):
                if backend(target) == code:
                    switch_ui(target)
                    revision = target
                    if queue:
                        queue.reload_pending = False
                    print(f"[dev] UI {target[:12]}", flush=True)
                    continue
                if queue and not queue.idle_for_reload():
                    continue
                print(f"[dev] Reloading {target[:12]}", flush=True)
                reload_requested.set()
                server.should_exit = True
                return

    def monitor_trial():
        startup_pending = True
        while not stopped.wait(3 if queue else 12):
            if not server.started or server.should_exit or getattr(app.state, "upgrade_review", None):
                continue
            try:
                if task_recovery.compute.backend_url() == WORKER:
                    if queue:
                        if startup_pending:
                            task_recovery.recover_standard(resident.active())
                            startup_pending = False
                        queue.tick()
                    else:
                        trial.tick(controller_services, torrent_client, api_run_postprocess_task, task_recovery.compute)
            except Exception as exc:
                print(f"[dev] trial check failed: {type(exc).__name__}", flush=True)

    if live:
        threading.Thread(target=monitor_trial, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=collect_results, daemon=True).start()
    try:
        server.run()
    finally:
        stopped.set()
    if reload_requested.is_set():
        os.chdir(ROOT / "versions" / (ROOT / "active").read_text())
        os.execv(sys.executable, [sys.executable, "-B", "-m", "devtools.unraid_server"])


if __name__ == "__main__":
    main()
