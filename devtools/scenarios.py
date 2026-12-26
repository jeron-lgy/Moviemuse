"""Build synthetic fixtures in a new directory, never overwrite a previous run."""
from __future__ import annotations

import json
import secrets
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from uuid import uuid4

SCENARIOS = {
    "demo": "综合演示（可派发、同番号冲突、失败重试、已入库）",
    "empty": "空白环境（无订阅、任务、样片）",
    "conflict": "同番号双种子，保留原绑定并阻止重复派发",
    "retry": "转码中断记录，可手动重试",
    "library": "已入库影片与历史任务",
    "upgrade": "升级核对页（模拟未确认版本，暂停业务）",
}


def make_clip(path: Path, frequency: int) -> None:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("创建样片需要 FFmpeg。可用 --restore empty 启动空白环境。")
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-n",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=6",
        "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=6",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], check=True, timeout=45)


def create(root: Path, scenario: str) -> Path:
    from app.controller.dependencies import ControllerServices
    from app.controller.postprocess_service import PostprocessService
    from app.controller.subscription_service import SubscriptionService
    from app.controller.system_settings import SystemSettingsService
    from app.controller.upgrade import prepare_controller

    if scenario not in SCENARIOS:
        raise ValueError("未知场景")
    run = root / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + scenario + "-" + uuid4().hex[:6])
    run.mkdir(mode=0o700)
    console = run / "console"
    worker = run / "worker"
    media = run / "media"
    for folder in (console, worker, media / "input", media / "output", run / "trash"):
        folder.mkdir(parents=True)
    SystemSettingsService(console)
    SystemSettingsService(worker)
    # Use the app's normal fresh-install path; only the review fixture lacks its marker.
    if scenario != "upgrade":
        services = ControllerServices(
            subscriptions=lambda: SubscriptionService(console),
            postprocess=lambda: PostprocessService(console),
            system_settings=lambda: SystemSettingsService(console),
            log=lambda *args: None, notify=lambda *args: {},
        )
        if prepare_controller(console, services) is not None:
            raise RuntimeError("新场景意外进入升级保护")
    subs = SubscriptionService(console)
    post = PostprocessService(console)
    initialize(subs, post, media, scenario)
    (run / "scenario.json").write_text(json.dumps({"scenario": scenario, "format": 1}), encoding="utf-8")
    return run


def initialize(subs, post, media: Path, scenario: str) -> None:
    subs.update_settings({"poll_enabled": False})
    post.update_settings({
        "worker_auto_run": False, "auto_transcode_enabled": True, "auto_subtitle_enabled": False,
        "external_qb_adopt_enabled": False, "external_qb_trash_source_enabled": False,
        "download_dir": str(media / "input"), "output_dir": str(media / "output"),
        "target_codec": "h265", "target_encoder": "libx265", "preset": "veryfast", "max_concurrency": 2,
    })
    if scenario != "empty":
        seed(subs, post, media, scenario)


def seed(subs, post, media: Path, scenario: str) -> None:
    def task(number, status, source="external_qb", suffix=""):
        clip = media / "input" / f"{number}{suffix}.mp4"
        make_clip(clip, 440 + len(suffix) * 110)
        item = post.create_task(av_id=number, task_type=source, status=status, target_codec="h265")
        return post.update_task(item["id"], input_path=str(clip))

    if scenario in {"demo", "upgrade"}:
        task("DEMO-101", "ready_to_run")
    if scenario in {"demo", "upgrade", "conflict"}:
        number = "DEMO-102"
        subs.subscribe_av({"id": number, "title": "本地测试 · 双种子冲突", "status": "pending"})
        for source, suffix, key in [("subscription", "-A", "a" * 40), ("external_qb", "-BB", "b" * 40)]:
            item = task(number, "waiting_worker", source, suffix)
            post.bind_qb_torrent(task_id=item["id"], av_id=number, torrent_hash=key, category="local",
                                 tags="demo", save_path=str(media / "input"), status="waiting_worker")
        subs.update_av_download(number, {"qb_hash": "a" * 40, "download_status": "waiting_worker"})
    if scenario in {"demo", "retry"}:
        item = task("DEMO-103", "failed")
        post.update_task(item["id"], error_code="worker_interrupted", error_message="模拟接收端重启，可重试")
    if scenario in {"demo", "library"}:
        number = "DEMO-104"
        path = media / "output" / number / f"{number}.mp4"
        make_clip(path, 880)
        item = post.create_task(av_id=number, task_type="subscription", status="completed")
        version = post.add_version(av_id=number, path=str(path), source_type="subscription",
                                   codec="h264", status="active", file_size=path.stat().st_size,
                                   metadata={"task_id": item["id"]})
        post.update_task(item["id"], output_path=str(path), data={"version_id": version["id"]})
        subs.subscribe_av({"id": number, "title": "本地测试 · 已确认入库"})
        subs.update_av_download(number, {"status": "in_library", "library_status": "in_library",
                                        "jellyfin_path": str(path), "download_status": "completed",
                                        "downloaded_at": 1700000000, "library_confirmed_at": 1700000000})


def configure_pair(run: Path, console_url: str, worker_url: str) -> None:
    from app.shared.subtitle_service import load_compute_config, save_compute_config

    # The two roles share only synthetic media. Rotate the local credential on each launch.
    token = secrets.token_urlsafe(32)
    for role in ("worker", "console"):
        path = run / role
        config = load_compute_config(path)
        for key in ("subtitle_path_map", "subtitle_output_dir", "whisper_model_dir"):
            config.pop(key, None)
        config.setdefault("default_translate_backend", "none")
        if role == "worker":
            config.update(subtitle_api_token=token, paired_controller_url=console_url)
        else:
            config.update(subtitle_backend_token=token, subtitle_backend_url=worker_url,
                          console_public_url=console_url)
        save_compute_config(path, config)
