"""Asset response validation, streaming and cache metadata."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from ..shared.runtime import is_relative_to


IMAGE_PROXY_HOSTS = ("javbus.com", "javdb.com", "jdbstatic.com", "dmm.co.jp", "libredmm.com", "javlibrary.com")


ASSET_IMAGE_MAX_BYTES = int(os.getenv("SUBSCRIPTION_ASSET_IMAGE_MAX_BYTES", str(12 * 1024 * 1024)))
ASSET_CACHE_MAX_BYTES = int(os.getenv("SUBSCRIPTION_ASSET_CACHE_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))
ASSET_MEDIA_MAX_BYTES = int(os.getenv("SUBSCRIPTION_ASSET_MEDIA_MAX_BYTES", str(300 * 1024 * 1024)))


ASSET_KIND_DIRS = {
    "cover": "covers",
    "screenshot": "screenshots",
    "actor": "actors",
    "trailer": "trailers",
    "image": "images",
}


def allowed_external_url(url: str, allowed_hosts: tuple[str, ...]) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts)


def asset_kind_dir(kind: str) -> str:
    return ASSET_KIND_DIRS.get(str(kind or "").strip().lower(), "images")


def asset_file_extension(media_type: str, source_url: str = "") -> str:
    content_type = str(media_type or "").split(";")[0].strip().lower()
    if content_type == "image/png":
        return ".png"
    if content_type == "image/webp":
        return ".webp"
    if content_type in {"image/jpeg", "image/jpg"}:
        return ".jpg"
    if content_type == "video/mp4":
        return ".mp4"
    if content_type == "video/webm":
        return ".webm"
    if content_type == "video/ogg":
        return ".ogg"
    if content_type in {"video/quicktime", "video/mov"}:
        return ".mov"
    suffix = Path(urlparse(source_url).path).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".webm", ".ogg", ".mov"}:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


def safe_asset_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip().upper()).strip(".-_")
    return (stem or hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:16])[:96]


def asset_file_from_record(data_dir: Path, asset: dict[str, Any]) -> Path | None:
    local_path = str(asset.get("local_path") or "").strip()
    if not local_path:
        return None
    target = (data_dir / local_path).resolve()
    if not is_relative_to(target, data_dir.resolve()) or not target.exists() or not target.is_file():
        return None
    return target


def asset_cache_headers(immutable: bool = False) -> dict[str, str]:
    if immutable:
        return {"Cache-Control": "public, max-age=31536000, immutable"}
    return {"Cache-Control": "public, max-age=86400"}


def image_source_rank(url: str) -> int:
    path = urlparse(str(url or "")).path.lower()
    name = Path(path).name
    if name.endswith("pl.jpg") or name.endswith("pl.png") or name.endswith("pl.webp"):
        return 40
    if name.endswith("ps.jpg") or name.endswith("ps.png") or name.endswith("ps.webp"):
        return 20
    if any(token in name for token in ("large", "big", "cover")):
        return 15
    return 10


def dmm_placeholder_image(url: str, content: bytes) -> bool:
    target = str(url or "").lower()
    if "pics.dmm.co.jp/mono/movie/adult/" not in target:
        return False
    return len(content or b"") <= 4096


def validate_media_response(resp: httpx.Response, url: str) -> str:
    resp.raise_for_status()
    media_type = resp.headers.get("content-type", "video/mp4").split(";")[0].strip() or "video/mp4"
    suffix = Path(urlparse(url).path).suffix.lower()
    if not media_type.lower().startswith("video/") and suffix not in {".mp4", ".webm", ".ogg", ".mov"}:
        raise HTTPException(status_code=415, detail="远端资源不是可持久化视频")
    content_length = int(resp.headers.get("content-length") or 0)
    if content_length > ASSET_MEDIA_MAX_BYTES:
        raise HTTPException(status_code=413, detail="预告超过本地缓存大小限制")
    return media_type


def stream_media_response(url: str) -> StreamingResponse:
    client = httpx.Client(timeout=45, follow_redirects=True)
    response = client.send(
        client.build_request("GET", url, headers={"User-Agent": "Mozilla/5.0"}),
        stream=True,
    )
    try:
        media_type = validate_media_response(response, url)
    except Exception:
        response.close()
        client.close()
        raise

    def iterator() -> Any:
        total = 0
        try:
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > ASSET_MEDIA_MAX_BYTES:
                    raise RuntimeError("预告超过本地缓存大小限制")
                yield chunk
        finally:
            response.close()
            client.close()

    return StreamingResponse(iterator(), media_type=media_type, headers=asset_cache_headers(False))


def serve_asset_record(data_dir: Path, asset: dict[str, Any]) -> FileResponse | None:
    asset_path = asset_file_from_record(data_dir, asset)
    if not asset_path:
        return None
    try:
        if dmm_placeholder_image(str(asset.get("source_url") or ""), asset_path.read_bytes()):
            return None
    except Exception:
        return None
    return FileResponse(
        asset_path,
        media_type=str(asset.get("media_type") or "image/jpeg"),
        headers=asset_cache_headers(bool(asset.get("immutable"))),
    )
