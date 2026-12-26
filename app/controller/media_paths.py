"""Media path comparison and NFO sidecar matching."""

from __future__ import annotations

import os
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..shared.runtime import local_now
from .catalog import canonical_av_id
from .scanner import detect_catalog_number


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts"}


POSTPROCESS_METADATA_IMAGE_SUFFIXES = ("fanart", "poster", "thumb")
POSTPROCESS_METADATA_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_FILE_GLOB_EXTENSIONS = ("*.mp4", "*.mkv", "*.avi", "*.mov", "*.wmv", "*.flv", "*.ts", "*.m2ts")


def nfo_actor_names(path: Path) -> list[str]:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return []
    names: list[str] = []
    seen: set[str] = set()
    for actor in root.findall("actor"):
        name = str(actor.findtext("name") or "").strip()
        if not name:
            continue
        key = re.sub(r"\s+", "", name).lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def directory_catalog_ids(directory: Path, nfo_files: list[Path]) -> set[str]:
    ids: set[str] = set()
    detected_dir = canonical_av_id(detect_catalog_number(directory.name))
    if detected_dir:
        ids.add(detected_dir)
    for nfo in nfo_files:
        if nfo.name.lower() == "movie.nfo":
            continue
        detected = canonical_av_id(detect_catalog_number(nfo.stem))
        if detected:
            ids.add(detected)
    for pattern in VIDEO_FILE_GLOB_EXTENSIONS:
        for video in directory.glob(pattern):
            detected = canonical_av_id(detect_catalog_number(video.stem))
            if detected:
                ids.add(detected)
    return ids


def nfo_repair_actor_node(name: str) -> ET.Element:
    actor = ET.Element("actor")
    name_node = ET.SubElement(actor, "name")
    name_node.text = name
    type_node = ET.SubElement(actor, "type")
    type_node.text = "Actor"
    return actor


def insert_nfo_actor_nodes(path: Path, actors: list[str]) -> dict[str, Any]:
    original_mode = 0o644
    try:
        original_mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    tree = ET.parse(path)
    root = tree.getroot()
    existing_keys = {re.sub(r"\s+", "", name).lower() for name in nfo_actor_names(path)}
    inserted: list[str] = []
    insert_at = len(root)
    for index, child in enumerate(list(root)):
        if child.tag == "fileinfo":
            insert_at = index
            break
    for name in actors:
        key = re.sub(r"\s+", "", name).lower()
        if not key or key in existing_keys:
            continue
        root.insert(insert_at, nfo_repair_actor_node(name))
        insert_at += 1
        existing_keys.add(key)
        inserted.append(name)
    if not inserted:
        return {"status": "skipped", "reason": "actor_exists", "inserted": []}
    try:
        ET.indent(tree, space="  ")
    except Exception:
        pass
    backup = path.with_name(f"{path.name}.bak-{local_now().strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    temp_path = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        tree.write(temp_path, encoding="utf-8", xml_declaration=True)
        try:
            temp_path.chmod(original_mode)
        except OSError:
            pass
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return {"status": "updated", "backup": str(backup), "inserted": inserted}


def nfo_is_backup_or_auxiliary(path: Path, output_root: Path) -> bool:
    try:
        relative = path.relative_to(output_root)
    except ValueError:
        relative = path
    lower_parts = {part.lower() for part in relative.parts}
    if lower_parts & {"nfo_back", "backup", "backups"}:
        return True
    name_lower = path.name.lower()
    return ".bak-" in name_lower or name_lower.startswith(".")


def matching_video_for_nfo(nfo_path: Path) -> Path | None:
    if nfo_path.stem.lower() == "movie":
        return None
    for suffix in VIDEO_EXTENSIONS:
        candidate = nfo_path.with_suffix(suffix)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def normalize_media_path(value: str) -> str:
    return str(value or "").replace("\\", "/").rstrip("/").lower()


def normalized_media_path_is_under(path_value: str, root_value: str) -> bool:
    path_norm = normalize_media_path(path_value)
    root_norm = normalize_media_path(root_value)
    if not root_norm:
        return True
    return path_norm == root_norm or path_norm.startswith(root_norm + "/")
