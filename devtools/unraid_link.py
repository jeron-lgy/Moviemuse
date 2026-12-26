"""Fixed peers and SSH-only operations for the paired development sandbox."""
import json
import os
import re
import sys
from pathlib import Path

from .activity import jobs_busy
from .server import local_connections
from .unraid_hosts import CONSOLE_HOST, HOSTS, WORKER_HOST, configure_trial

CONSOLE = f"http://{CONSOLE_HOST}:18197"
WORKER = f"http://{WORKER_HOST}:18198"
MEDIA = rf"\\{CONSOLE_HOST}\appdata\moviemuse-dev\test-media"
OLLAMA = "http://127.0.0.1:18199"
MODEL = "gemma3:12b"
STANDARD_INPUT = rf"\\{CONSOLE_HOST}\media\moviemuse\downloads"
STANDARD_OUTPUT = rf"\\{CONSOLE_HOST}\media\moviemuse\processing\transcode"
PATH_MAP = "/sandbox=" + MEDIA
DATA = Path("/data")


def connections(peer, *, subscription_web=False, trial=False):
    def check(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple):
            target = args[1][:2]
        elif event == "socket.getaddrinfo":
            target = args[:2]
        else:
            return local_connections(event, args)
        if target == peer:
            return
        if subscription_web and trial and target == (HOSTS["qb"], 8089):
            return
        # Only the opt-in Unraid controller uses web sources and the two LAN proxies.
        if subscription_web and (target[1] in (80, 443, "80", "443") or
                                 target in ((HOSTS["proxy"], 7890), (CONSOLE_HOST, 8191))):
            return
        local_connections(event, args)
    return check


def compute_config(token, worker):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("开发配对凭据格式异常")
    settings = dict(subtitle_path_map=PATH_MAP, whisper_model="small", subtitle_workers_auto=False,
                    subtitle_max_workers=1, translation_max_workers=1,
                    default_translate_backend="ollama", ollama_url=OLLAMA, ollama_model=MODEL)
    if worker:
        return dict(settings, subtitle_api_token=token, paired_controller_url=CONSOLE,
                    whisper_device="cuda", whisper_compute_type="float16")
    return dict(settings, subtitle_backend_token=token, subtitle_backend_url=WORKER, console_public_url=CONSOLE)


def paired_settings_match(saved, desired):
    # The controller also stores model inventory and translation settings. A
    # reconnect must validate every paired value without clearing these extras.
    return bool(desired) and all(saved.get(k) == value for k, value in desired.items())


def operation(request):
    if request["action"] == "standard_automatic":
        from app.controller.subscriptions import resident
        if (DATA / ".subscription-preview").is_file():
            os.environ["MOVIEMUSE_SUBSCRIPTION_PREVIEW"] = "1"
        if type(request["enabled"]) is not bool:
            raise ValueError("自动订阅开关异常")
        return resident.set_auto(request["enabled"])
    if request["action"] == "trial":
        from app.controller.subscriptions.trial import transfer
        if (DATA / ".subscription-preview").is_file():
            os.environ["MOVIEMUSE_SUBSCRIPTION_PREVIEW"] = "1"
        return transfer(request)
    from app.main import api_run_postprocess_task, controller_services, task_recovery
    from app.shared.subtitle_service import load_compute_config, save_compute_config

    post = controller_services.postprocess()
    action = request["action"]
    if action == "arm_trial":
        from app.controller.subscriptions import trial
        import time
        if not (DATA / ".subscription-preview").is_file():
            raise RuntimeError("需要订阅开发副本")
        os.environ["MOVIEMUSE_SUBSCRIPTION_PREVIEW"] = "1"
        state = trial.read()
        if state.get("phase") != "preparing" or jobs_busy(DATA) or post.list_tasks(limit=1):
            raise RuntimeError("仅允许启用新的空闲实测副本")
        trial.check_settings(controller_services, state)
        status = task_recovery.compute.status()
        if (not status.get("online") or status.get("worker_id") != state["worker"]
                or task_recovery.compute.backend_url() != WORKER
                or time.time() - (trial.ROOT / ".trial-online").stat().st_mtime > 60):
            raise RuntimeError("开发 Worker 或传输进程未就绪")
        trial.update(state, "armed", message="单片实测已就绪")
        return trial.public()
    if action == "regression":
        from .pair_checks import execute
        return execute(request)
    if action == "pair":
        desired = compute_config(request["token"], False)
        saved = load_compute_config(DATA)
        if jobs_busy(DATA):
            if not paired_settings_match(saved, desired):
                raise RuntimeError("开发任务正在运行，暂不变更配对")
        else:
            if not paired_settings_match(saved, desired):
                save_compute_config(DATA, {**saved, **desired})
            controller_services.subscriptions().update_settings({"poll_enabled": False})
            settings = dict(worker_auto_run=False, external_qb_adopt_enabled=False,
                            external_qb_trash_source_enabled=False, download_dir="/sandbox/input",
                            output_dir="/sandbox/output")
            if os.getenv("MOVIEMUSE_STANDARD") != "1":
                settings["max_concurrency"] = 1
            post.update_settings(settings)
        return {"paired": True}

    if action in {"probe", "configure"}:
        status = task_recovery.compute.status()
        if action == "configure" and status.get("online") and not jobs_busy(DATA):
            from app.controller.subtitles.config import sync_remote_compute_settings
            if status.get("worker_id") != request["worker_id"] or task_recovery.compute.backend_url() != WORKER:
                raise RuntimeError("开发 Worker 身份不匹配")
            sync_remote_compute_settings()
        return {k: status.get(k) for k in ("online", "worker_id", "compute_enabled", "protocol_mode")}

    number = request["number"]
    if not re.fullmatch("MMDEV-[0-9]{12}", number):
        raise ValueError("仅接受开发样片编号")
    if action == "run":
        # New product directories need group read as well as write for SMB clients.
        os.umask(0o007)
        source = Path("/sandbox/input") / (number + ".mp4")
        if source.resolve() != source or not source.is_file() or jobs_busy(DATA):
            raise RuntimeError("样片不可用或已有开发任务在运行")
        config = load_compute_config(DATA)
        if not paired_settings_match(config, compute_config(request["token"], False)):
            raise RuntimeError("请先重启双端开发环境以确认端点和路径")
        settings = post.get_settings()
        if (settings["output_dir"] != "/sandbox/output" or settings["download_dir"] != "/sandbox/input"
                or any(settings[k] for k in ("worker_auto_run", "external_qb_adopt_enabled",
                                             "external_qb_trash_source_enabled"))):
            raise RuntimeError("开发配置已变化，请重新启动双端环境")
        status = task_recovery.compute.status()
        if not status.get("online") or status.get("worker_id") != request["worker_id"]:
            raise RuntimeError("开发 Worker 身份不符或离线")
        if any(t["av_id"] == number for t in post.list_tasks(limit=None)):
            raise ValueError("样片编号已使用")
        post.update_settings(dict(auto_transcode_enabled=True, auto_subtitle_enabled=True,
                                  target_codec="av1", target_encoder="av1_nvenc", preset="p1",
                                  preset_flag="-preset", ffmpeg_mode="standard", crf=36))
        task = post.create_task(av_id=number, task_type="external_qb", status="ready_to_run",
                                target_codec="av1", needs_subtitle=True)
        post.update_task(task["id"], input_path=str(source))
        result = api_run_postprocess_task(task["id"])
        return {"id": task["id"], "status": result["status"]}
    if action != "result":
        raise ValueError("未知联调操作")
    task = post.get_task(request["id"])
    if not task or task["av_id"] != number:
        raise ValueError("样片任务不匹配")
    events = post.list_events(task["id"])
    versions = [v for v in post.list_versions(number) if v["status"] == "active"]
    return dict(status=task["status"], error=task.get("error_code"), output=task["output_path"],
                events=[row["stage"] for row in reversed(events)], versions=len(versions),
                subtitle=bool(versions and versions[0]["has_chinese_subtitle"]),
                codec=versions[0]["codec"] if versions else "", worker=task["data"].get("worker_id"),
                callback=task["data"].get("worker_done", {}).get("job_id"))


if __name__ == "__main__":
    if os.getenv("MOVIEMUSE_INSTANCE_ID") != "unraid-dev" or os.getenv("APP_DATA_DIR") != "/data":
        sys.exit("只允许在独立开发容器执行")
    os.umask(0o077)
    configure_trial()
    sys.addaudithook(connections((WORKER_HOST, 18198)))
    print(json.dumps(operation(json.load(sys.stdin))), flush=True)
