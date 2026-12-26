"""Jellyfin library queries and refresh requests."""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

from ..media_paths import normalize_media_path
from .playback import JellyfinPlayback


def jellyfin_auth_headers(config: dict[str, Any]) -> dict[str, str]:
    api_key = str(config.get("api_key") or "").strip()
    return {"Authorization": f'MediaBrowser Token="{api_key}"'} if api_key else {}


def find_jellyfin_match(
    av_id: str,
    title: str,
    config: dict[str, Any],
    *,
    raise_errors: bool = False,
) -> dict[str, str] | None:
    matches = find_jellyfin_matches(av_id, title, config, raise_errors=raise_errors)
    return matches[0] if matches else None


def refresh_jellyfin_library(config: dict[str, Any]) -> dict[str, Any]:
    if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
        return {"status": "skipped", "message": "订阅预览模式不刷新 Jellyfin"}
    base_url = str(config.get("url") or "").strip().rstrip("/")
    headers = jellyfin_auth_headers(config)
    if not base_url or not headers:
        return {"status": "skipped", "message": "未配置 Jellyfin URL 或 API Key"}
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            response = client.post(f"{base_url}/Library/Refresh", headers=headers)
            response.raise_for_status()
        return {"status": "ok", "message": "Jellyfin 媒体库刷新已触发"}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def refresh_subtitle_item(config: dict[str, Any], number: str, video: str, *,
                          existing_only: bool = False) -> dict[str, str]:
    """Promote newly published sidecars without rescanning unrelated libraries."""
    base = str(config.get("url") or "").strip().rstrip("/")
    headers = jellyfin_auth_headers(config)
    if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1" or not (base and headers and number and video):
        return {"status": "skipped"}
    params = {
        "Recursive": "true", "CollapseBoxSetItems": "false", "IncludeItemTypes": "Movie,Video,Episode",
        "Fields": "Path", "EnableImages": "false", "EnableUserData": "false",
    }
    if config.get("library_id"):
        params["ParentId"] = str(config["library_id"])
    try:
        with httpx.Client(base_url=base, headers=headers, timeout=12) as client:
            playback = JellyfinPlayback(client, number, video, "")
            for query in ({"SearchTerm": number, "Limit": 40},
                          {"SortBy": "DateCreated", "SortOrder": "Descending", "Limit": 100}):
                payload = client.get("/Items", params={**params, **query}).raise_for_status().json()
                ids = {item["Id"] for item in payload["Items"] if item.get("Id") and item.get("Path") == video}
                if len(ids) > 1:
                    raise ValueError("成品路径匹配了多个 Jellyfin 条目")
                if ids:
                    item_id = ids.pop()
                    if not re.fullmatch(r"[a-zA-Z0-9_-]+", item_id):
                        raise ValueError("无效的 Jellyfin 条目 ID")
                    playback.notify(item_id)
                    return {"status": "ok", "item_id": item_id}
            if existing_only:
                return {"status": "not_indexed"}
            playback.notify()
            return {"status": "ok", "method": "path"}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"status": "error", "message": jellyfin_lookup_error_message(exc)}


def jellyfin_lookup_error_message(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Jellyfin API 返回 HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "Jellyfin API 请求超时"
    if isinstance(exc, httpx.HTTPError):
        return f"Jellyfin API 连接失败：{type(exc).__name__}"
    return f"Jellyfin API 响应异常：{type(exc).__name__}"


def find_jellyfin_matches(
    av_id: str,
    title: str,
    config: dict[str, Any],
    *,
    raise_errors: bool = False,
    include_sources: bool = False,
) -> list[dict[str, Any]]:
    base_url = str(config.get("url") or "").strip().rstrip("/")
    headers = jellyfin_auth_headers(config)
    if not base_url or not headers or not av_id:
        return []
    user_id = get_jellyfin_user_id(config)
    search_terms = [av_id]
    if title and title != av_id:
        search_terms.append(title)
    library_id = str(config.get("library_id") or "").strip()
    matches: list[dict[str, Any]] = []
    # Keep suffixes like -C while excluding longer catalog numbers and prefixes.
    number = re.compile(r"(?<![A-Z0-9])" + re.escape(av_id) + r"(?![0-9])", re.IGNORECASE)
    seen: set[str] = set()
    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            for term in search_terms:
                path = f"/Users/{user_id}/Items" if user_id else "/Items"
                params = {
                    "Recursive": "true",
                    "CollapseBoxSetItems": "false",
                    "IncludeItemTypes": "Movie,Video,Episode",
                    "SearchTerm": term,
                    "Limit": "20",
                    "Fields": "Path,MediaSources,MediaStreams" if include_sources else "Path,ProviderIds",
                }
                if library_id:
                    params["ParentId"] = library_id
                resp = client.get(
                    f"{base_url}{path}",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
                    raise ValueError("Jellyfin 未返回有效条目列表")
                for item in payload["Items"]:
                    if not isinstance(item, dict):
                        raise ValueError("Jellyfin 条目格式无效")
                    name = str(item.get("Name") or "")
                    path_value = str(item.get("Path") or "")
                    if number.search(name) or number.search(path_value):
                        item_id = str(item.get("Id") or "")
                        key = item_id or normalize_media_path(path_value)
                        if key and key not in seen:
                            seen.add(key)
                            match: dict[str, Any] = {"id": item_id, "name": name, "path": path_value}
                            if include_sources:
                                match["sources"] = item.get("MediaSources") or []
                            matches.append(match)
    except (httpx.HTTPError, ValueError) as exc:
        if raise_errors:
            raise RuntimeError(jellyfin_lookup_error_message(exc)) from exc
        return []
    return matches


def get_jellyfin_libraries(config: dict[str, Any]) -> list[dict[str, str]]:
    base_url = str(config.get("url") or "").strip().rstrip("/")
    headers = jellyfin_auth_headers(config)
    if not base_url or not headers:
        return []
    user_id = get_jellyfin_user_id(config)
    params = {"IncludeItemTypes": "CollectionFolder", "Recursive": "false"}
    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            # Some servers expose user libraries as views, with no CollectionFolder items.
            paths = [(f"/Users/{user_id}/Items", params), (f"/Users/{user_id}/Views", {})] if user_id else []
            paths.append(("/Items", params))
            for path, query in paths:
                resp = client.get(f"{base_url}{path}", headers=headers, params=query)
                if resp.status_code in (404, 405):
                    continue
                resp.raise_for_status()
                items = resp.json().get("Items", [])
                libraries = [
                    {
                        "id": str(item.get("Id") or ""),
                        "name": str(item.get("Name") or ""),
                        "type": str(item.get("CollectionType") or item.get("Type") or ""),
                    }
                    for item in items
                    if item.get("Id") and item.get("Name")
                ]
                if libraries:
                    return libraries
    except (httpx.HTTPError, ValueError):
        return []
    return []


def get_jellyfin_user_id(config: dict[str, Any]) -> str:
    base_url = str(config.get("url") or "").strip().rstrip("/")
    headers = jellyfin_auth_headers(config)
    username = str(config.get("username") or "").strip()
    if not base_url or not headers or not username:
        return ""
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as client:
            resp = client.get(f"{base_url}/Users", headers=headers)
            resp.raise_for_status()
            for user in resp.json():
                if str(user.get("Name") or "").lower() == username.lower():
                    return str(user.get("Id") or "")
    except (httpx.HTTPError, ValueError):
        return ""
    return ""
