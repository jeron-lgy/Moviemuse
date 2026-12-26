"""Development-only API checks. Executed over SSH in moviemuse-dev."""
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx

from .activity import jobs_busy
from .unraid_link import DATA, WORKER, compute_config


def client():
    hint = (DATA / "initial_admin_password.txt").read_text()
    password = re.search(r"Password: (.+)", hint).group(1)
    c = httpx.Client(base_url="http://127.0.0.1:18180", timeout=60, trust_env=False)
    c.post("/api/auth/login", json={"username": "admin", "password": password}).raise_for_status()
    return c


def check_links(number, post, subs, library, c):
    if any(t["av_id"] == number for t in post.list_tasks(limit=None)):
        raise ValueError("重复编号")
    hashes = [hashlib.sha256((number + suffix).encode()).hexdigest()[:40] for suffix in "ab"]
    subs.subscribe_av({"id": number, "title": "开发回归 · 多来源冲突"})
    keys = []
    for i, origin in enumerate(("subscription", "external_qb")):
        key = post.create_task(av_id=number, task_type=origin, status="waiting_worker")["id"]
        post.update_task(key, input_path=f"/sandbox/input/{number}-{i}.mp4")
        post.bind_qb_torrent(task_id=key, av_id=number, torrent_hash=hashes[i], category="local",
                             tags="dev", save_path="/sandbox/input", status="waiting_worker")
        keys.append(key)
    failed = post.create_task(av_id=number, task_type="external_qb", status="failed")["id"]
    post.update_task(failed, input_path=f"/sandbox/input/{number}-2.mp4")
    subs.update_av_download(number, {"qb_hash": hashes[0], "download_status": "waiting_worker"})

    def current():
        return next(a for a in subs.get_subscribed_av() if a["id"] == number)

    before = current()
    c.get("/api/subscriptions/av").raise_for_status()
    library.sync_subscription_task_state(post.get_task(keys[1]))
    assert current() == before
    batch = c.post("/api/postprocess/tasks/run-selected", json={"task_ids": keys + keys}).raise_for_status().json()
    assert batch["selected"] == 2 and all(r["reason"] == "same_av_conflict" for r in batch["results"])
    for key in keys + [failed]:
        action = "retry" if key == failed else "run"
        reply = c.post(f"/api/postprocess/tasks/{key}/{action}", json={}).raise_for_status().json()
        assert reply.get("reason") == "same_av_conflict"
        assert not post.get_task(key)["data"].get("worker_job_id")
    items = {i["raw"]["id"]: i for i in c.get("/api/task-center").raise_for_status().json()["items"]}
    assert all(not items[k]["can_run"] and items[k]["raw"]["dispatch_blocked"] for k in keys)
    assert current()["qb_hash"] == hashes[0]
    assert all(post.get_qb_torrent(h)["task_id"] == k for h, k in zip(hashes, keys))
    subs.update_av_download(number, {"qb_hash": "", "download_status": "error"})
    try:
        unbound = current()
        _, held = library.reconcile_subscription_existing_media(unbound)
        assert held["status"] == "conflict" and current() == unbound
    finally:
        subs.update_av_download(number, {"qb_hash": hashes[0], "download_status": "waiting_worker"})
    return dict(keys=keys, failed=failed, binding="preserved", ambiguous="conflict", dispatched=0,
                conflict_retry_offered=items[failed]["can_retry"])


def execute(request):
    from app.main import controller_services, subscription_library, task_recovery
    from app.shared.subtitle_service import load_compute_config

    number = request["number"]
    if not re.fullmatch("MMDEV-[0-9]{12}", number):
        raise ValueError("非开发样片编号")
    config = load_compute_config(DATA)
    if config != compute_config(request["token"], False) or task_recovery.compute.backend_url() != WORKER:
        raise RuntimeError("开发配对已变化")
    post = controller_services.postprocess()
    prefs = post.get_settings()
    if (prefs["output_dir"] != "/sandbox/output" or prefs["download_dir"] != "/sandbox/input"
            or any(prefs[k] for k in ("worker_auto_run", "external_qb_adopt_enabled", "external_qb_trash_source_enabled"))
            or controller_services.subscriptions().get_settings()["poll_enabled"]):
        raise RuntimeError("开发设置已变化")
    case = request["case"]
    with closing(client()) as c:
        if case in {"links", "race", "interrupt"}:
            if jobs_busy(DATA):
                raise RuntimeError("等待开发任务完成")
            status = task_recovery.compute.status()
            if not status.get("online") or status.get("worker_id") != request["worker_id"]:
                raise RuntimeError("开发 Worker 不匹配")
            if case == "links":
                return check_links(number, post, controller_services.subscriptions(), subscription_library, c)
            source = Path("/sandbox/input") / (number + ".mp4")
            if (source.resolve() != source or not source.is_file()
                    or any(t["av_id"] == number for t in post.list_tasks(limit=None))):
                raise ValueError("样片缺失或编号已使用")
            post.update_settings(dict(auto_transcode_enabled=True, auto_subtitle_enabled=True,
                                      target_codec="av1", target_encoder="av1_nvenc", preset="p1",
                                      preset_flag="-preset", ffmpeg_mode="standard", crf=36))
            key = post.create_task(av_id=number, task_type="external_qb", status="ready_to_run",
                                   target_codec="av1", needs_subtitle=case == "race")["id"]
            post.update_task(key, input_path=str(source))
            def submit(_):
                r = c.post(f"/api/postprocess/tasks/{key}/run", json={})
                body = r.raise_for_status().json()
                return (body["status"], body.get("reason"))
            with ThreadPoolExecutor(max_workers=6) as pool:
                responses = list(pool.map(submit, range(6 if case == "race" else 1)))
            return {"id": key, "responses": responses}

        key = request["id"]
        task = post.get_task(key)
        if not task or task["av_id"] != number or task["input_path"] != f"/sandbox/input/{number}.mp4":
            raise ValueError("开发样片绑定不匹配")
        if case == "retry":
            if task["status"] not in {"failed", "completed"} or jobs_busy(DATA):
                raise ValueError("任务不在可重试状态")
            response = c.post(f"/api/postprocess/tasks/{key}/retry", json={})
            return {"http": response.status_code, "status": response.json().get("status")}
        if case != "inspect":
            raise ValueError("未知测试")
        version = post.active_version(number) or {}
        data = task["data"]
        return dict(status=task["status"], code=task["error_code"], job=data.get("worker_job_id"),
                    subtitle_job=data.get("subtitle_job_id"), version=version.get("id"),
                    has_subtitle=version.get("has_chinese_subtitle"),
                    events=[r["stage"] for r in reversed(post.list_events(key))])
