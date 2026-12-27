"""Handle WeCom messages, search choices and subscription commands."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any, Callable

from ..dependencies import ControllerServices
from ..metadata.search import CatalogSearch
from ..mteam_service import download_mteam_torrent, search_mteam
from ..postprocessing.qbittorrent import TorrentClient
from ..subscription_status import subscription_is_in_library
from ..subscriptions.acquisition import SubscriptionAcquisition
from ..subscriptions.library import SubscriptionLibrary
from ..subscriptions.metadata import SubscriptionMetadata
from ..subscriptions.polling import SubscriptionPolling
from ..subscriptions.selection import SubscriptionSelection
from ..wechat import (
    compact_wechat_text,
    format_wechat_mteam_candidates,
    format_wechat_subscription_stats,
    get_wechat_session,
    likely_av_id_query,
    merge_wechat_stats,
    reserve_wechat_action,
    sorted_mteam_candidates,
    summarize_search_result,
    update_wechat_session,
    wechat_download_stats,
    wechat_numeric_choice,
)
from .wechat_client import send_wechat_work_text


@dataclass
class WeChatCommands:
    services: ControllerServices
    torrent_client: TorrentClient
    catalog_search: CatalogSearch
    subscription_selection: SubscriptionSelection
    subscription_library: SubscriptionLibrary
    acquisition: SubscriptionAcquisition
    subscription_polling: SubscriptionPolling
    subscription_metadata: SubscriptionMetadata

    def run_wechat_background_reply(self, config: dict[str, Any], user_id: str, action: str, build_reply: Callable[[], str]) -> bool:
        if not reserve_wechat_action(user_id, action):
            return False

        def worker() -> None:
            try:
                reply = build_reply()
            except Exception as exc:
                reply = f"操作失败：{exc}"
                self.services.log("error", "wechat", "企业微信后台操作失败", {"user_id": user_id, "action": action, "error": str(exc)})
            if not str(reply or "").strip():
                return
            try:
                send_wechat_work_text(config, user_id, reply)
            except Exception as exc:
                self.services.log("error", "wechat", "企业微信后台结果推送失败", {"user_id": user_id, "action": action, "error": str(exc)})

        threading.Thread(target=worker, name=f"wechat-action-{action}", daemon=True).start()
        return True

    def wechat_search_mteam_candidates(self, user_id: str, query: str) -> str:
        settings_data = self.services.system_settings().get()
        result = search_mteam(query, settings_data, limit=12)
        torrents = sorted_mteam_candidates(query, result.get("results") or [])
        update_wechat_session(
            user_id,
            last_query=query,
            mteam_query=query,
            mteam_candidates=torrents[:8],
            mteam_pending_query="",
        )
        if not torrents:
            message = str(result.get("message") or "")
            return f"MTeam 没有找到资源：{query}" + (f"\n{message}" if message else "")
        return format_wechat_mteam_candidates(query, torrents)

    def schedule_wechat_mteam_search(self, config: dict[str, Any], user_id: str, query: str) -> None:
        def worker() -> None:
            try:
                reply = self.wechat_search_mteam_candidates(user_id, query)
            except Exception as exc:
                reply = f"MTeam 搜索失败：{query}\n{exc}"
                update_wechat_session(user_id, mteam_pending_query="", mteam_candidates=[])
                self.services.log("error", "wechat", "企业微信 MTeam 搜索失败", {"query": query, "user_id": user_id, "error": str(exc)})
            try:
                send_wechat_work_text(config, user_id, reply)
            except Exception as exc:
                self.services.log("error", "wechat", "企业微信 MTeam 搜索结果推送失败", {"query": query, "user_id": user_id, "error": str(exc)})

        threading.Thread(target=worker, name=f"wechat-mteam-search-{query}", daemon=True).start()

    def wechat_download_mteam_candidate(self, user_id: str, choice: int) -> str:
        session = get_wechat_session(user_id)
        pending_query = str(session.get("mteam_pending_query") or "").strip()
        candidates = session.get("mteam_candidates") if isinstance(session.get("mteam_candidates"), list) else []
        if pending_query and not candidates:
            return f"MTeam 正在搜索：{pending_query}\n结果出来后再回复数字选择。"
        if not candidates:
            return "当前没有可选择的 MTeam 结果。请先发送番号搜索，例如：SNOS-250"
        if choice < 1 or choice > len(candidates):
            return f"数字超出范围，请回复 1 到 {len(candidates)}。"
        torrent = candidates[choice - 1] if isinstance(candidates[choice - 1], dict) else {}
        torrent_id = str(torrent.get("id") or "").strip()
        title = str(torrent.get("title") or torrent_id or "").strip()
        query = str(session.get("mteam_query") or "").strip()
        if not torrent_id:
            return f"第 {choice} 个结果缺少 MTeam 种子 ID，不能直接下载。请换一个编号。"
        settings_data = self.services.system_settings().get()
        self.services.log("info", "wechat", "企业微信选择 MTeam 种子下载", {
            "stage": "wechat_mteam_choice_download_start",
            "user_id": user_id,
            "query": query,
            "choice": choice,
            "torrent_id": torrent_id,
            "title": title,
        })
        try:
            torrent_bytes, filename = download_mteam_torrent(torrent_id, settings_data)
            qb_result = self.torrent_client.add_torrent_to_qbittorrent(torrent_bytes, filename, settings_data.get("qbittorrent", {}))
            status = str(qb_result.get("status") or "ok")
            accepted = status in {"ok", "exists", "sent"}
            update_wechat_session(user_id, mteam_candidates=[], mteam_selected=torrent)
            self.services.log("info" if accepted else "error", "wechat", "企业微信选择 MTeam 种子处理完成", {
                "stage": "wechat_mteam_choice_download_done",
                "user_id": user_id,
                "query": query,
                "choice": choice,
                "torrent_id": torrent_id,
                "status": status,
                "message": qb_result.get("message", ""),
            })
            prefix = "已推送到 qBittorrent" if accepted else "qBittorrent 未接受种子"
            return (
                f"已选择：{choice}. {compact_wechat_text(title, 90)}\n"
                f"{prefix}\n"
                f"状态：{status}\n"
                f"详情：{qb_result.get('message') or ''}"
            ).strip()
        except Exception as exc:
            self.services.log("error", "wechat", "企业微信选择 MTeam 种子下载失败", {
                "stage": "wechat_mteam_choice_download_error",
                "user_id": user_id,
                "query": query,
                "choice": choice,
                "torrent_id": torrent_id,
                "error": str(exc),
            })
            return f"下载失败：{compact_wechat_text(title, 90)}\n{exc}"

    def wechat_subscribe_av_result(self, query: str) -> dict[str, Any]:
        results = self.catalog_search.cached_subscription_search(query, "av")
        if not results:
            return {"status": "not_found", "message": f"没有找到番号：{query}", "stats": {"pushed": 0, "completed": 0, "predownload": 0}}
        av = self.catalog_search.prepare_subscription_av_payload(results[0])
        verification = self.subscription_selection.actor_limit_verification(av, context="wechat_subscribe")
        if not verification["ok"]:
            return {"status": "skipped", "message": f"{av.get('id') or query} {verification['reason'] or '超过共演人数限制'}，已跳过。", "stats": {"pushed": 0, "completed": 0, "predownload": 0}}
        av = verification["payload"]
        self.subscription_library.apply_jellyfin_status(av, arm_library_notification=True, confirmation_source="baseline")
        saved = self.services.subscriptions().subscribe_av(av)
        if not saved:
            return {"status": "skipped", "message": "该番号已设置不再下载", "stats": {"pushed": 0, "completed": 0, "predownload": 0}}
        download_result = {"status": "skipped", "message": ""}
        if not subscription_is_in_library(saved):
            download_result = self.acquisition.download_av_from_mteam(saved)
        stats = wechat_download_stats(download_result, saved)
        return {
            "status": "ok",
            "subscription": saved,
            "download": download_result,
            "stats": stats,
            "message": (
            f"已订阅：{saved.get('id')}\n"
            f"标题：{saved.get('title') or '-'}\n"
            f"状态：{saved.get('status') or '-'}\n"
            f"下载：{download_result.get('status')} {download_result.get('message') or ''}".strip()
            ),
        }

    def wechat_subscribe_av(self, query: str) -> str:
        result = self.wechat_subscribe_av_result(query)
        return f"{format_wechat_subscription_stats(result.get('stats') or {})}\n{result.get('message') or ''}".strip()

    def wechat_refresh_actress_result(self, query: str) -> dict[str, Any]:
        service = self.services.subscriptions()
        actress = next(
            (
                item for item in service.get_subscribed_actresses()
                if str(item.get("id") or "").lower() == query.lower() or str(item.get("name") or "").lower() == query.lower()
            ),
            None,
        )
        if not actress:
            results = self.catalog_search.cached_subscription_search(query, "actress")
            if not results:
                return {"status": "not_found", "message": f"没有找到女优：{query}", "stats": {"pushed": 0, "completed": 0, "predownload": 0}}
            actress = service.subscribe_actress(self.subscription_metadata.enriched_actress_payload(results[0]))
        result = self.subscription_polling.subscribe_latest_for_actress(actress, future_only=True, download=False)
        stats_items: list[dict[str, int]] = []
        for item in result.get("added") or []:
            if not isinstance(item, dict):
                continue
            av_id = str(item.get("id") or "")
            latest = next((row for row in service.get_subscribed_av() if row.get("id") == av_id), item)
            download_result = {
                "status": latest.get("download_status") or ("skipped" if subscription_is_in_library(latest) else ""),
                "message": latest.get("download_message") or "",
            }
            stats_items.append(wechat_download_stats(download_result, latest))
        stats = merge_wechat_stats(stats_items)
        return {
            "status": "ok",
            "actress": actress,
            "result": result,
            "stats": stats,
            "message": (
            f"女优最新轮询完成\n"
            f"已刷新：{actress.get('name') or actress.get('id')}\n"
            f"新增订阅：{len(result.get('added') or [])}\n"
            f"跳过：{len(result.get('skipped') or [])}\n"
            f"错误：{len(result.get('errors') or [])}"
            ),
        }

    def wechat_refresh_actress(self, query: str) -> str:
        result = self.wechat_refresh_actress_result(query)
        return str(result.get("message") or "").strip()

    def wechat_refresh_subscriptions_result(self) -> dict[str, Any]:
        result = self.subscription_polling.download_pending_subscriptions()
        stats_items: list[dict[str, int]] = []
        service = self.services.subscriptions()
        for row in result.get("results") or []:
            if not isinstance(row, dict):
                continue
            av_id = str(row.get("av_id") or "")
            subscription = next((item for item in service.get_subscribed_av() if item.get("id") == av_id), {})
            stats_items.append(wechat_download_stats(row, subscription))
        stats = merge_wechat_stats(stats_items)
        return {
            "status": "ok",
            "stats": stats,
            "result": result,
            "message": (
                f"检查订阅番号：{result.get('checked') or 0}\n"
                f"推送下载：{result.get('sent') or 0}\n"
                f"结果数：{len(result.get('results') or [])}"
            ),
        }

    def wechat_refresh_subscriptions(self) -> str:
        result = self.wechat_refresh_subscriptions_result()
        return f"{format_wechat_subscription_stats(result.get('stats') or {})}\n{result.get('message') or ''}".strip()

    def wechat_refresh_all_actresses_result(self) -> dict[str, Any]:
        service = self.services.subscriptions()
        actresses = [item for item in service.get_subscribed_actresses() if item.get("poll_enabled", True)]
        stats_items: list[dict[str, int]] = []
        refreshed = 0
        added = 0
        skipped = 0
        errors: list[str] = []
        for actress in actresses:
            try:
                result = self.subscription_polling.subscribe_latest_for_actress(actress, future_only=True, download=False)
                refreshed += 1
                added += len(result.get("added") or [])
                skipped += len(result.get("skipped") or [])
                errors.extend(str(item) for item in result.get("errors") or [])
                for item in result.get("added") or []:
                    if not isinstance(item, dict):
                        continue
                    av_id = str(item.get("id") or "")
                    latest = next((row for row in service.get_subscribed_av() if row.get("id") == av_id), item)
                    download_result = {
                        "status": latest.get("download_status") or ("skipped" if subscription_is_in_library(latest) else ""),
                        "message": latest.get("download_message") or "",
                    }
                    stats_items.append(wechat_download_stats(download_result, latest))
            except Exception as exc:
                errors.append(f"{actress.get('name') or actress.get('id')}: {exc}")
        stats = merge_wechat_stats(stats_items)
        return {
            "status": "ok",
            "stats": stats,
            "message": (
                f"女优最新轮询完成\n"
                f"已刷新订阅女优：{refreshed}/{len(actresses)}\n"
                f"新增订阅：{added}\n"
                f"跳过：{skipped}\n"
                f"错误：{len(errors)}"
            ),
        }

    def handle_wechat_text_message(self, config: dict[str, Any], user_id: str, content: str) -> str:
        text = str(content or "").strip()
        if not text:
            return "请输入番号或女优名。"
        choice = wechat_numeric_choice(text)
        if choice is not None:
            return self.wechat_download_mteam_candidate(user_id, choice)
        subscribe_match = re.match(r"^(订阅|subscribe)\s+(.+)$", text, re.I)
        if subscribe_match:
            return self.wechat_subscribe_av(subscribe_match.group(2).strip())
        refresh_match = re.match(r"^(刷新|refresh)\s+(.+)$", text, re.I)
        if refresh_match:
            return self.wechat_refresh_actress(refresh_match.group(2).strip())
        av_query = likely_av_id_query(text)
        if av_query:
            session = get_wechat_session(user_id)
            if str(session.get("mteam_pending_query") or "") == av_query:
                return f"MTeam 正在搜索：{av_query}\n结果出来后会推送编号列表。"
            update_wechat_session(user_id, last_query=av_query, mteam_pending_query=av_query, mteam_candidates=[])
            self.schedule_wechat_mteam_search(dict(config), user_id, av_query)
            return f"正在搜索 MTeam：{av_query}\n结果出来后会推送编号列表，回复数字即可选择下载。"
        av_results = self.catalog_search.cached_subscription_search(text, "av")
        if av_results:
            update_wechat_session(user_id, last_av=av_results[0], last_query=text)
            return summarize_search_result(av_results[0], "av")
        actress_results = self.catalog_search.cached_subscription_search(text, "actress")
        if actress_results:
            update_wechat_session(user_id, last_actress=actress_results[0], last_query=text)
            return summarize_search_result(actress_results[0], "actress")
        return f"没有找到：{text}\n可以发送番号、女优名，或发送“订阅 番号”“刷新 女优名”。"

    def handle_wechat_menu_event(self, config: dict[str, Any], user_id: str, event_key: str) -> str:
        session = get_wechat_session(user_id)
        if event_key == "MM_REFRESH_SUBSCRIPTIONS":
            self.run_wechat_background_reply(
                dict(config),
                user_id,
                "refresh_subscriptions",
                lambda: f"{format_wechat_subscription_stats((result := self.wechat_refresh_subscriptions_result()).get('stats') or {})}\n{result.get('message') or ''}".strip(),
            )
            return ""
        if event_key == "MM_SUBSCRIBE_LAST":
            av = session.get("last_av") if isinstance(session.get("last_av"), dict) else {}
            av_id = str(av.get("id") or session.get("last_query") or "").strip()
            if not av_id:
                return "请先发送一个番号搜索，再点击“一键订阅”。"
            result = self.wechat_subscribe_av_result(av_id)
            return f"{format_wechat_subscription_stats(result.get('stats') or {})}\n{result.get('message') or ''}".strip()
        if event_key == "MM_REFRESH_ACTRESS":
            actress = session.get("last_actress") if isinstance(session.get("last_actress"), dict) else {}
            query = str(actress.get("id") or actress.get("name") or "").strip()
            action = f"refresh_actress:{query or 'all'}"
            if query:
                self.run_wechat_background_reply(
                    dict(config),
                    user_id,
                    action,
                    lambda: str((result := self.wechat_refresh_actress_result(query)).get("message") or "").strip(),
                )
                return ""
            self.run_wechat_background_reply(
                dict(config),
                user_id,
                action,
                lambda: str((result := self.wechat_refresh_all_actresses_result()).get("message") or "").strip(),
            )
            return ""
        return "用法：发送番号搜索 MTeam，回复数字选择下载；菜单“下载”检查已订阅番号的 MTeam 资源；菜单“最新”轮询已订阅女优的新番号。"

    def process_wechat_callback_message(self, config: dict[str, Any], payload: dict[str, str]) -> str:
        user_id = payload.get("FromUserName") or ""
        msg_type = payload.get("MsgType") or ""
        if msg_type == "text":
            return self.handle_wechat_text_message(config, user_id, payload.get("Content") or "")
        if msg_type == "event":
            return self.handle_wechat_menu_event(config, user_id, payload.get("EventKey") or payload.get("Event") or "")
        return "已收到。请发送番号搜索 MTeam，或发送女优名进行搜索。"
