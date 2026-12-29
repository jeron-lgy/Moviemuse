"""Exercise the compiled console and FastAPI together in a disposable, networkless controller image.

Pipe this file to python -B - inside the image. See docs/releases/v3.2.10.md.
All application data lives in a temporary directory. The browser never submits a download.
"""
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


ORIGIN = "http://moviemuse.invalid"
WASH = "/api/subscriptions/standard/wash"


def connect(context, client, errors):
    """Route the real browser to the in-process app, allowing only non-destructive interactions."""
    def handle(route):
        request = route.request
        url = urlsplit(request.url)
        allowed = request.method == "GET" or (
            request.method == "POST" and url.path == WASH
            and request.post_data_json.get("action") in {"status", "compare", "follow", "stop"}
        )
        if url.hostname != "moviemuse.invalid" or not allowed:
            errors.append(f"Unexpected {request.method} {url.path}")
            return route.abort()
        path = url.path + ("?" + url.query if url.query else "")
        response = client.request(request.method, path, content=request.post_data,
                                  headers={"Content-Type": request.headers.get("content-type", "application/json")})
        if response.status_code >= 400:
            errors.append(f"{response.status_code} {url.path}")
        return route.fulfill(status=response.status_code, body=response.content,
                             content_type=response.headers.get("content-type", "text/plain"))

    context.route("**/*", handle)
    page = context.new_page()
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    return page


def button(page, label):
    return page.get_by_role("button", name=label, exact=True)


def check_wash(page, watches):
    page.goto(ORIGIN + "/subscriptions", wait_until="networkidle")
    if not button(page, "洗版").is_visible():
        page.get_by_text("已入库", exact=True).first.click()
    button(page, "洗版").click()
    button(page, "持续追踪").wait_for()
    dialog = page.locator("dialog[open]")
    assert "仅可独立下载" in dialog.inner_text()
    assert not dialog.evaluate("el => el.scrollWidth > el.clientWidth + 2")
    for label in ("优先中字", "优先 4K", "智能洗版"):
        button(page, label).click()
        page.get_by_text("DEMO-123 4K LTX 中字", exact=True).wait_for()
    button(page, "持续追踪").click()
    button(page, "停止追踪").wait_for()
    assert watches()["DEMO-123"]["mode"] == "smart"
    button(page, "停止追踪").click()
    button(page, "持续追踪").wait_for()
    assert not watches()
    button(page, "独立下载").click()
    button(page, "确认只下载").wait_for()
    button(page, "返回比较").click()
    dialog.get_by_text("关闭", exact=True).click()


def check_cache(page, client, service, listings, charts):
    page.goto(ORIGIN + "/makers", wait_until="networkidle")
    assert page.locator(".cover-frame").count() == 14
    for count in (28, 42, 56, 60):
        button(page, "加载更多").click()
        page.locator(".cover-frame").nth(count - 1).wait_for()
    assert not button(page, "加载更多").count()
    page.reload(wait_until="networkidle")
    assert [call.args[2] for call in listings.call_args_list] == [15, 60]

    page.goto(ORIGIN + "/rankings", wait_until="networkidle")
    body = page.locator("body")
    assert charts.call_count == 1 and "TEST-001" in body.inner_text()
    page.reload(wait_until="networkidle")
    assert charts.call_count == 1 and "SQLite" in body.inner_text()
    with service._connect() as db:
        db.execute("UPDATE subscription_metadata_cache SET expires_at=1")
    charts.side_effect = OSError("Simulated source outage")
    page.reload(wait_until="networkidle")
    assert charts.call_count == 2 and "更新失败" in body.inner_text() and "TEST-001" in body.inner_text()
    run = "/api/subscriptions/tasks/ranking_refresh/run"
    failed = client.post(run, json={}).raise_for_status().json()
    assert failed["status"] == "failed" and len(failed["result"]["errors"]) == 3
    page.goto(ORIGIN + "/automation", wait_until="networkidle")
    row = page.locator(".task-row").filter(has_text="ranking_refresh")
    assert row.get_by_text("失败", exact=True).count() == 1

    def missing_page(kind, term, limit, **kwargs):
        items = [dict(id=f"RANK-{n:03}", rank=n, name=f"Demo {n}") for n in range(1, limit+1)
                 if term != "week" or not 41 <= n <= 60]
        return dict(kind=kind, term=term, fetched_at=time.time(), items=items)

    charts.side_effect = missing_page
    page.goto(ORIGIN + "/rankings", wait_until="networkidle")
    assert "榜单缺页" in body.inner_text() and "TEST-001" in body.inner_text()
    mixed = client.post(run, json={}).raise_for_status().json()
    assert mixed["status"] == "partial" and mixed["result"]["refreshed_count"] == 2
    page.goto(ORIGIN + "/automation", wait_until="networkidle")
    assert row.get_by_text("部分失败", exact=True).count() == 1
    assert all(label in body.inner_text() for label in ("厂牌发售更新", "DMM/FANZA 榜单更新", "已暂停"))
    tasks = client.get("/api/subscriptions/tasks").json()["tasks"]
    maker = next(task for task in tasks if task["id"] == "maker_refresh")
    if maker["timezone"] != "UTC":
        assert maker["timezone"] in body.inner_text()
    expected = page.evaluate("""timestamp => new Date(timestamp * 1000).toLocaleTimeString([],
        {hour: '2-digit', minute: '2-digit'})""", maker["next_run_at"])
    actual = page.locator(".task-row").filter(has_text="maker_refresh").locator(".next-run").inner_text()
    assert " ".join(expected.split()) in " ".join(actual.split()), (actual, expected)


def check(root):
    # Configure before importing the application. Only the packaged controller supplies the UI assets.
    os.environ.update(APP_DATA_DIR=str(root / "data"), MEDIA_DIRS=str(root / "media"), TRASH_DIR=str(root / "trash"),
                      MOVIEMUSE_INSTANCE_ID="offline-check", MOVIEMUSE_TIMEZONE="Asia/Shanghai",
                      MOVIEMUSE_ADMIN_PASSWORD=secrets.token_urlsafe(26))
    from app import main
    from app.controller.metadata import rankings
    from app.controller.subscriptions import manual_wash, resident

    assert resident.production() and Path("frontend/dist/index.html").is_file()
    titles = [dict(id=f"TEST-{n:03}", title=f"Local Item {n}") for n in range(1, 101)]
    offers = [dict(id="12", title="DEMO-123 4K LTX 中字", seeders=3, size="4 GB")]

    def listing(url, name, limit, **kwargs):
        return titles[:limit]

    def board(kind, term, limit, **kwargs):
        return dict(kind=kind, term=term, fetched_at=time.time(), items=titles[:limit])

    with (patch.object(main.listings, "fetch_listing_sources", side_effect=listing) as listings,
          patch.object(rankings.dmm, "get_ranking", side_effect=board) as charts,
          patch.object(main, "search_mteam", return_value=dict(results=offers, connected=True)),
          TestClient(main.app) as client, sync_playwright() as pw):
        login = dict(username=client.get("/api/auth/me").json()["username"],
                     password=os.environ["MOVIEMUSE_ADMIN_PASSWORD"])
        assert client.post("/api/auth/login", json=login).is_success
        service = main.get_subscription_service()
        assert service.db_file.resolve().is_relative_to(root)
        service.subscribe_av(dict(id="DEMO-123", title="DEMO-123", library_status="in_library", status="completed",
                                  jellyfin_item_id="local", download_status="completed"))
        before = service.get_subscribed_av()
        errors = []
        browser = pw.chromium.launch(headless=True, args=["--disable-background-networking", "--disable-dev-shm-usage"])
        try:
            for width in (1440, 390):
                context = browser.new_context(viewport=dict(width=width, height=900), service_workers="block", timezone_id="UTC",
                                              is_mobile=width == 390, has_touch=width == 390)
                page = connect(context, client, errors)
                check_wash(page, manual_wash.watches)
                if width == 1440:
                    check_cache(page, client, service, listings, charts)
                context.close()
                assert not errors, errors
                assert service.get_subscribed_av() == before and not resident.active()
                print(f"Passed console check at {width}px")
        finally:
            browser.close()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(Path(directory).resolve())
