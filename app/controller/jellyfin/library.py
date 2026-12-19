"""Jellyfin library queries and refresh requests."""

from __future__ import annotations

from typing import Any

import httpx

from ..media_paths import normalize_media_path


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
    base_url = str(config.get("url") or "").strip().rstrip("/")
    api_key = str(config.get("api_key") or "").strip()
    if not base_url or not api_key:
        return {"status": "skipped", "message": "未配置 Jellyfin URL 或 API Key"}
    headers = {"X-Emby-Token": api_key}
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            response = client.post(f"{base_url}/Library/Refresh", headers=headers)
            response.raise_for_status()
        return {"status": "ok", "message": "Jellyfin 媒体库刷新已触发"}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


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
) -> list[dict[str, str]]:
    base_url = str(config.get("url") or "").strip().rstrip("/")
    api_key = str(config.get("api_key") or "").strip()
    if not base_url or not api_key or not av_id:
        return []
    user_id = get_jellyfin_user_id(config)
    search_terms = [av_id]
    if title and title != av_id:
        search_terms.append(title)
    headers = {"X-Emby-Token": api_key}
    library_id = str(config.get("library_id") or "").strip()
    matches: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            for term in search_terms:
                path = f"/Users/{user_id}/Items" if user_id else "/Items"
                params = {
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Video,Episode",
                    "SearchTerm": term,
                    "Limit": "20",
                    "Fields": "Path,ProviderIds",
                }
                if library_id:
                    params["ParentId"] = library_id
                resp = client.get(
                    f"{base_url}{path}",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                for item in resp.json().get("Items", []):
                    name = str(item.get("Name") or "")
                    path_value = str(item.get("Path") or "")
                    haystack = f"{name} {path_value}".lower()
                    if av_id.lower() in haystack:
                        item_id = str(item.get("Id") or "")
                        key = item_id or normalize_media_path(path_value)
                        if key and key not in seen:
                            seen.add(key)
                            matches.append({"id": item_id, "name": name, "path": path_value})
    except (httpx.HTTPError, ValueError) as exc:
        if raise_errors:
            raise RuntimeError(jellyfin_lookup_error_message(exc)) from exc
        return []
    return matches


def get_jellyfin_libraries(config: dict[str, Any]) -> list[dict[str, str]]:
    base_url = str(config.get("url") or "").strip().rstrip("/")
    api_key = str(config.get("api_key") or "").strip()
    if not base_url or not api_key:
        return []
    user_id = get_jellyfin_user_id(config)
    headers = {"X-Emby-Token": api_key}
    params = {"IncludeItemTypes": "CollectionFolder", "Recursive": "false"}
    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            paths = [f"/Users/{user_id}/Items"] if user_id else []
            paths.append("/Items")
            for path in paths:
                resp = client.get(f"{base_url}{path}", headers=headers, params=params)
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
    api_key = str(config.get("api_key") or "").strip()
    username = str(config.get("username") or "").strip()
    if not base_url or not api_key or not username:
        return ""
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as client:
            resp = client.get(f"{base_url}/Users", headers={"X-Emby-Token": api_key})
            resp.raise_for_status()
            for user in resp.json():
                if str(user.get("Name") or "").lower() == username.lower():
                    return str(user.get("Id") or "")
    except (httpx.HTTPError, ValueError):
        return ""
    return ""
