"""Preview and apply NFO actor repairs and Jellyfin metadata refreshes."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException

from ..catalog import canonical_av_id
from ..dependencies import ControllerServices
from ..media_paths import (
    directory_catalog_ids,
    insert_nfo_actor_nodes,
    matching_video_for_nfo,
    nfo_actor_names,
    nfo_is_backup_or_auxiliary,
    normalize_media_path,
)
from ..postprocess_service import DEFAULT_POSTPROCESS_OUTPUT_DIR
from ..postprocessing.media import path_under
from ..scanner import detect_catalog_number
from .integration import JellyfinIntegration
from .library import get_jellyfin_libraries, get_jellyfin_user_id, jellyfin_auth_headers


def jellyfin_people_names(item: dict[str, Any]) -> list[str]:
    people = item.get("People") if isinstance(item.get("People"), list) else []
    names: list[str] = []
    seen: set[str] = set()
    for person in people:
        if not isinstance(person, dict):
            continue
        person_type = str(person.get("Type") or person.get("Role") or "").strip().lower()
        if person_type and person_type != "actor":
            continue
        name = str(person.get("Name") or "").strip()
        key = re.sub(r"\s+", "", name).lower()
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return names


@dataclass
class JellyfinRepair:
    services: ControllerServices
    jellyfin: JellyfinIntegration

    def nfo_actor_repair_candidates(self, *, apply: bool = False) -> dict[str, Any]:
        post_settings = self.services.postprocess().get_settings()
        output_root = Path(str(post_settings.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
        payload: dict[str, Any] = {
            "status": "ok",
            "root": str(output_root),
            "dry_run": not apply,
            "checked_dirs": 0,
            "repairable_dirs": 0,
            "target_files": 0,
            "repaired_files": 0,
            "items": [],
            "skipped": [],
        }
        if not output_root.exists() or not output_root.is_dir():
            payload["status"] = "skipped"
            payload["reason"] = "output_dir_missing"
            return payload

        directories = sorted({path.parent for path in output_root.rglob("*.nfo") if path.is_file()})
        for directory in directories:
            if directory == output_root:
                payload["skipped"].append({"directory": str(directory), "reason": "skip_output_root"})
                continue
            nfo_files = sorted(path for path in directory.glob("*.nfo") if path.is_file())
            if len(nfo_files) < 2:
                continue
            payload["checked_dirs"] += 1
            catalog_ids = directory_catalog_ids(directory, nfo_files)
            if len(catalog_ids) > 1:
                payload["skipped"].append({"directory": str(directory), "reason": "multiple_catalog_ids", "catalog_ids": sorted(catalog_ids)})
                continue
            file_rows: list[dict[str, Any]] = []
            actor_names: list[str] = []
            actor_keys: set[str] = set()
            for nfo in nfo_files:
                actors = nfo_actor_names(nfo)
                for name in actors:
                    key = re.sub(r"\s+", "", name).lower()
                    if key and key not in actor_keys:
                        actor_keys.add(key)
                        actor_names.append(name)
                file_rows.append({"path": str(nfo), "name": nfo.name, "actors": actors})
            targets = [row for row in file_rows if not row["actors"]]
            sources = [row for row in file_rows if row["actors"]]
            if not actor_names or not targets:
                continue

            item: dict[str, Any] = {
                "directory": str(directory),
                "catalog_id": sorted(catalog_ids)[0] if catalog_ids else "",
                "actors": actor_names,
                "source_files": [row["name"] for row in sources],
                "target_files": [row["name"] for row in targets],
                "results": [],
            }
            payload["repairable_dirs"] += 1
            payload["target_files"] += len(targets)
            if apply:
                for target in targets:
                    path = Path(str(target["path"]))
                    if not path_under(path, output_root):
                        result = {"file": target["name"], "status": "skipped", "reason": "outside_output_dir"}
                    else:
                        try:
                            result = {"file": target["name"], **insert_nfo_actor_nodes(path, actor_names)}
                        except Exception as exc:
                            result = {"file": target["name"], "status": "failed", "reason": str(exc)}
                    if result.get("status") == "updated":
                        payload["repaired_files"] += 1
                    item["results"].append(result)
            payload["items"].append(item)
        return payload

    def find_jellyfin_item_for_video(self, av_id: str, video_path: Path, config: dict[str, Any]) -> dict[str, Any] | None:
        base_url = str(config.get("url") or "").strip().rstrip("/")
        api_key = str(config.get("api_key") or "").strip()
        if not base_url or not api_key or not av_id:
            return None
        user_id = get_jellyfin_user_id(config)
        endpoint = f"/Users/{user_id}/Items" if user_id else "/Items"
        library_id = str(config.get("library_id") or "").strip()
        expected_path = normalize_media_path(str(video_path))
        params = {
            "Recursive": "true",
            "CollapseBoxSetItems": "false",
            "IncludeItemTypes": "Movie,Video,Episode",
            "SearchTerm": av_id,
            "Limit": "20",
            "Fields": "Path,People,ProviderIds,MediaSources",
        }
        if library_id:
            params["ParentId"] = library_id
        try:
            with httpx.Client(timeout=15, follow_redirects=True) as client:
                response = client.get(f"{base_url}{endpoint}", headers=jellyfin_auth_headers(config), params=params)
                response.raise_for_status()
                items = response.json().get("Items", [])
        except (httpx.HTTPError, ValueError):
            return None
        fallback: dict[str, Any] | None = None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            path_value = str(item.get("Path") or "")
            haystack = f"{item.get('Name') or ''} {path_value}".lower()
            if av_id.lower() not in haystack:
                continue
            if not fallback:
                fallback = item
            if expected_path and normalize_media_path(path_value) == expected_path:
                return item
        return fallback

    def jellyfin_item_with_people(self, item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        if "People" in item:
            return item
        item_id = str(item.get("Id") or "").strip()
        if not item_id:
            return item
        try:
            detail = self.jellyfin.fetch_jellyfin_item(item_id, config)
        except HTTPException:
            return item
        if not isinstance(detail, dict):
            return item
        merged = {**item, **detail}
        if "People" not in merged and "People" in detail:
            merged["People"] = detail["People"]
        return merged

    def refresh_jellyfin_item_metadata(self, item_id: str, config: dict[str, Any]) -> dict[str, Any]:
        if os.getenv("MOVIEMUSE_SUBSCRIPTION_PREVIEW") == "1":
            return {"status": "skipped", "reason": "subscription_preview"}
        base_url = str(config.get("url") or "").strip().rstrip("/")
        api_key = str(config.get("api_key") or "").strip()
        clean_item_id = str(item_id or "").strip()
        if not base_url or not api_key:
            return {"status": "skipped", "reason": "jellyfin_not_configured"}
        if not clean_item_id:
            return {"status": "skipped", "reason": "missing_item_id"}
        params = {
            "Recursive": "false",
            "MetadataRefreshMode": "FullRefresh",
            "ImageRefreshMode": "Default",
            "ReplaceAllMetadata": "true",
            "ReplaceAllImages": "false",
        }
        try:
            with httpx.Client(timeout=20, follow_redirects=True) as client:
                response = client.post(
                    f"{base_url}/Items/{clean_item_id}/Refresh",
                    headers=jellyfin_auth_headers(config),
                    params=params,
                )
                response.raise_for_status()
            return {"status": "refreshed"}
        except Exception as exc:
            return {"status": "failed", "reason": str(exc)}

    def jellyfin_actor_refresh_candidates(self, *, apply: bool = False) -> dict[str, Any]:
        post_settings = self.services.postprocess().get_settings()
        output_root = Path(str(post_settings.get("output_dir") or DEFAULT_POSTPROCESS_OUTPUT_DIR))
        config = self.jellyfin.jellyfin_config()
        payload: dict[str, Any] = {
            "status": "ok",
            "root": str(output_root),
            "dry_run": not apply,
            "checked_nfos": 0,
            "actor_nfos": 0,
            "matched_items": 0,
            "target_items": 0,
            "refreshed_items": 0,
            "items": [],
            "skipped": [],
        }
        if not output_root.exists() or not output_root.is_dir():
            payload["status"] = "skipped"
            payload["reason"] = "output_dir_missing"
            return payload
        if not str(config.get("url") or "").strip() or not str(config.get("api_key") or "").strip():
            payload["status"] = "skipped"
            payload["reason"] = "jellyfin_not_configured"
            return payload

        for nfo in sorted(output_root.rglob("*.nfo")):
            if not nfo.is_file() or nfo_is_backup_or_auxiliary(nfo, output_root):
                continue
            payload["checked_nfos"] += 1
            actors = nfo_actor_names(nfo)
            if not actors:
                continue
            payload["actor_nfos"] += 1
            video = matching_video_for_nfo(nfo)
            if not video:
                payload["skipped"].append({"nfo": str(nfo), "reason": "matching_video_missing"})
                continue
            av_id = canonical_av_id(detect_catalog_number(nfo.stem))
            if not av_id:
                payload["skipped"].append({"nfo": str(nfo), "reason": "catalog_id_missing"})
                continue
            item = self.find_jellyfin_item_for_video(av_id, video, config)
            if not item:
                payload["skipped"].append({"nfo": str(nfo), "video": str(video), "av_id": av_id, "reason": "jellyfin_item_missing"})
                continue
            payload["matched_items"] += 1
            item = self.jellyfin_item_with_people(item, config)
            item_people = jellyfin_people_names(item)
            if item_people:
                continue
            row: dict[str, Any] = {
                "av_id": av_id,
                "nfo": str(nfo),
                "video": str(video),
                "actors": actors,
                "item_id": str(item.get("Id") or ""),
                "item_name": str(item.get("Name") or ""),
                "item_path": str(item.get("Path") or ""),
                "results": [],
            }
            payload["target_items"] += 1
            if apply:
                result = self.refresh_jellyfin_item_metadata(row["item_id"], config)
                if result.get("status") == "refreshed":
                    payload["refreshed_items"] += 1
                row["results"].append(result)
            payload["items"].append(row)
        return payload

    def api_jellyfin_libraries(self) -> dict[str, object]:
        settings_data = self.services.system_settings().get()
        return {"libraries": get_jellyfin_libraries(settings_data.get("jellyfin", {}))}

    def api_jellyfin_nfo_actor_repair_preview(self) -> dict[str, object]:
        return {"result": self.nfo_actor_repair_candidates(apply=False)}

    def api_jellyfin_nfo_actor_repair_apply(self) -> dict[str, object]:
        return {"result": self.nfo_actor_repair_candidates(apply=True)}

    def api_jellyfin_actor_refresh_preview(self) -> dict[str, object]:
        return {"result": self.jellyfin_actor_refresh_candidates(apply=False)}

    def api_jellyfin_actor_refresh_apply(self) -> dict[str, object]:
        return {"result": self.jellyfin_actor_refresh_candidates(apply=True)}

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/jellyfin/libraries", self.api_jellyfin_libraries, methods=["GET"])
        app.add_api_route("/api/jellyfin/nfo-actor-repair", self.api_jellyfin_nfo_actor_repair_preview, methods=["GET"])
        app.add_api_route("/api/jellyfin/nfo-actor-repair", self.api_jellyfin_nfo_actor_repair_apply, methods=["POST"])
        app.add_api_route("/api/jellyfin/actor-refresh", self.api_jellyfin_actor_refresh_preview, methods=["GET"])
        app.add_api_route("/api/jellyfin/actor-refresh", self.api_jellyfin_actor_refresh_apply, methods=["POST"])
