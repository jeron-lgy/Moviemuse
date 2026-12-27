"""Read-only comparison of copied subscriptions with their original qB and Jellyfin entries."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re

import httpx

from ..catalog import canonical_av_id
from ..jellyfin.library import jellyfin_auth_headers
from ..postprocessing.qbittorrent import historical_receipt
from ..subscription_status import subscription_is_in_library
from . import trial, resident


def fingerprint(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


def _digest(row):
    value = row.get("qb_hash") or historical_receipt(row.get("download_message", ""))
    return value.lower() if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value) else ""


def _items(client, uid, **query):
    response = client.get("/Items", params=dict(UserId=uid, Recursive="true", Fields="Path,MediaSources",
        IncludeItemTypes="Movie,Video,Episode", CollapseBoxSetItems="false", Limit=80, **query)).raise_for_status().json()
    items = response["Items"]
    if len(items) != response["TotalRecordCount"]:
        raise ValueError("匹配结果不完整")
    return items


def _qb_evidence(row, qb):
    receipt = historical_receipt(row.get("download_message", ""))
    if receipt and row.get("qb_hash") and receipt != row["qb_hash"].lower():
        return "conflict"
    if not qb:
        return "missing" if row.get("qb_hash") or receipt else "unbound"
    if (qb.get("state") in ("missingFiles", "error") or qb.get("progress") != 1
            or qb.get("amount_left") != 0 or not qb.get("content_path")):
        return "incomplete"
    path = PurePosixPath(row.get("jellyfin_path") or ".")
    content = PurePosixPath(qb["content_path"])
    if (not content.is_absolute() or ".." in content.parts or not trial.matches_title(
            row["id"], {"title": str(content) + " " + str(qb.get("name", ""))})):
        return "conflict"
    if path.is_relative_to(content):
        return "bound" if row.get("qb_hash") else "receipt"
    if not row.get("jellyfin_item_id") or path.is_relative_to("/media/study3"):
        return "conflict"
    return "separate"


def classify(row, qb, stored, hits, has_task=False):
    """Only an unambiguous, playable entry at the original path may clear stale state."""
    path = row.get("jellyfin_path") or ""
    old_id = row.get("jellyfin_item_id") or ""
    matching = [item for item in hits if item.get("Path") == path and path]
    exact = matching[0] if len(matching) == 1 else {}
    item_id = exact.get("Id") or ""
    state = _qb_evidence(row, qb)
    jf = ("absent" if not old_id else "missing" if not stored else
          "exact" if stored.get("Path") == path else "changed")
    wire = "added_torrent_ids" in (row.get("download_message") or "")
    stale = (row.get("download_status") != "completed"
             or "等待" in (row.get("download_message") or "") or wire or not subscription_is_in_library(row))
    result = dict(id=row["id"], scope="history", qb=state, jellyfin=jf, matches=len(hits),
                  exact=len(matching), stale=stale, receipt=wire)
    def finish(action, reason, code, patch=None):
        sources = [(s.get("Id"), s.get("Path"), s.get("Size")) for s in exact.get("MediaSources") or []]
        token = fingerprint([row, result, item_id, sources, code, (qb or {}).get("content_path"), patch])
        return dict(result, action=action, reason=reason, code=code, _proof=token, _patch=patch)
    if has_task or (row.get("wash") or {}).get("status") in ("requested", "downloading", "error"):
        return finish("review", "存在其他任务或洗版记录，保留原绑定", "task")
    if state in ("incomplete", "missing", "conflict"):
        return finish("review", {"incomplete":"原下载不完整或文件缺失", "missing":"未找到原 qB 哈希",
                                 "conflict":"qB 与历史路径或番号冲突"}[state], "qb_" + state)
    if jf == "changed":
        return finish("review", "原 Jellyfin ID 的播放路径已变", "path_changed")
    if len(hits) > 1:
        return finish("review", "Jellyfin 存在多个同番号条目", "multiple")
    if not exact:
        return finish("review", "Jellyfin 未唯一匹配原路径", "unmatched")
    if old_id and (jf == "missing" or old_id != item_id):
        return finish("review", "同路径条目 ID 已变，保留旧记录", "id_changed")
    sources = exact.get("MediaSources") or []
    if (not re.fullmatch(r"[0-9a-fA-F-]{32,36}", item_id) or not path.startswith("/media/")
            or ".." in PurePosixPath(path).parts or not trial.matches_title(row["id"], {"title":path})
            or len(sources) != 1 or sources[0].get("Path") != path or not sources[0].get("Size")
            or sources[0].get("IsRemote") or exact.get("IsFolder")):
        return finish("review", "播放源或路径证据不足", "source")
    if not old_id and state not in {"bound", "receipt"}:
        return finish("review", "缺少原种子凭据，不按番号认领", "unbound")
    if not stale:
        return finish("keep", "原条目与路径一致", "aligned")
    if wire and state != "receipt":
        return finish("review", "添加回执需要单独核对", "wire")
    reason, code = ("更新已入库文案", "normalize") if old_id else (
        ("qB 已添加，补记 Jellyfin 确认", "add_receipt") if wire else
        ("原路径已确认，补记 Jellyfin 条目", "confirm"))
    patch = dict(download_status="completed", download_message="已核对历史入库记录")
    if not old_id or not subscription_is_in_library(row):
        patch.update(status="in_library", library_status="in_library", jellyfin_item_id=item_id,
                     library_confirmation_source="jellyfin")
    return finish("repair", reason, code, patch)


def groups(services):
    rows = {r["id"]: deepcopy(r) for r in services.subscriptions().get_subscribed_av()}
    history = resident.jobs()
    managed = {j["av"] for j in history if j.get("hash") or j["phase"] not in resident.TERMINAL}
    enrolled = resident.enrolled(history)
    state = trial.available_state()
    waiting = {k for k, row in rows.items() if k not in managed and k in enrolled
               and trial.existing_allowed(row, state, enrolled)}
    return rows, managed, waiting


def inspect_history(services, rows, report=lambda: None):
    from .history_links import Inventory, inspect
    from . import history_audit

    if not rows:
        return []
    audit = None
    if resident.production():
        with services.postprocess()._connect() as conn:
            audit = history_audit.Context(conn)
    config = trial.check_settings(services, trial.available_state())
    jf, qb = config["jellyfin"], config["qbittorrent"]
    if not qb.get("api_key"):
        raise ValueError("缺少只读查询所需连接")
    with httpx.Client(base_url=qb.get("url", trial.QB).rstrip("/"), headers={"Authorization":"Bearer " + qb["api_key"]},
                      trust_env=False, timeout=15) as client:
        # One snapshot per explicit preview or confirmation. A hash-only lookup cannot
        # detect when a different download already owns a prospective playback path.
        torrents = client.get("/api/v2/torrents/info").raise_for_status().json()
        if not isinstance(torrents, list) or (not torrents and any(_digest(row) for row in rows)):
            raise ValueError("下载器清单不可用")
        paths, task_states = services.postprocess().history_reservations()
        index = Inventory(torrents, services.subscriptions().get_subscribed_av(), paths)
        index.context = audit
    # As in standard_runner.playback, use the configured controller proxy for Jellyfin.
    # qB above stays on its pinned LAN connection.
    with httpx.Client(base_url=jf["url"], headers=jellyfin_auth_headers(jf), timeout=15) as client:
        uid, = [u["Id"] for u in client.get("/Users").raise_for_status().json() if u["Name"] == jf["username"]]
        ids = sorted({v for r in rows if re.fullmatch(r"[a-fA-F0-9-]{32,36}", v := r.get("jellyfin_item_id") or "")})
        stored = {}
        for i in range(0, len(ids), 20):
            stored.update({item["Id"]:item for item in _items(client, uid, Ids=",".join(ids[i:i+20]))})
        results = []
        for row in rows:
            av = row["id"]
            hits = _items(client, uid, SearchTerm=av)
            tasks = task_states.get(canonical_av_id(av), set())
            has_tasks = bool(tasks)
            result = classify(row, index.by_hash.get(_digest(row)), stored.get(row.get("jellyfin_item_id")),
                              hits, has_tasks)
            finding = inspect(row, result, hits, index, client, uid, has_tasks=has_tasks,
                              tasks_completed=tasks == {"completed"})
            if audit:
                history_audit.assess(audit, row, stored.get(row.get("jellyfin_item_id")), finding, client, hits)
            results.append(finding)
            report()
        return results
