"""Cover prewarming, placeholder detection, image and trailer proxy endpoints."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response

from ...shared.runtime import settings
from ..assets import (
    ASSET_IMAGE_MAX_BYTES,
    ASSET_MEDIA_MAX_BYTES,
    IMAGE_PROXY_HOSTS,
    allowed_external_url,
    asset_cache_headers,
    asset_file_extension,
    asset_kind_dir,
    dmm_placeholder_image,
    image_source_rank,
    safe_asset_stem,
    serve_asset_record,
    stream_media_response,
    validate_media_response,
)
from ..catalog import canonical_av_id, metadata_item_released, normalize_cover_url, normalize_image_fields
from ..dependencies import ControllerServices
from ..subscriptions.identities import METADATA_DETAIL_TTL
from .cache import MetadataCache, metadata_cache_key


asset_prewarm_lock = threading.RLock()
asset_prewarm_pending: set[str] = set()
DMM_PLACEHOLDER_COVER_CACHE: dict[str, tuple[float, bool]] = {}
DMM_PLACEHOLDER_COVER_CACHE_LOCK = threading.RLock()
DMM_PLACEHOLDER_COVER_CACHE_TTL = int(os.getenv("DMM_PLACEHOLDER_COVER_CACHE_TTL_SECONDS", "86400"))

DMM_PLACEHOLDER_COVER_CACHE_MAX_ENTRIES = max(
    100,
    int(os.getenv("DMM_PLACEHOLDER_COVER_CACHE_MAX_ENTRIES", "4096")),
)


def dmm_placeholder_cover_cache_key(url: str) -> str:
    return metadata_cache_key("dmm_cover_placeholder", normalize_cover_url(str(url or "").strip()))


def image_proxy_url(source_url: str, av_id: str = "", kind: str = "image", *, immutable: bool = False) -> str:
    url = normalize_cover_url(source_url) if kind == "cover" else str(source_url or "").strip()
    if not url:
        return ""
    if url.startswith(("/api/proxy/image", "data:")):
        return url
    params: dict[str, str] = {"url": url}
    safe_kind = str(kind or "image").strip().lower()
    if safe_kind:
        params["kind"] = safe_kind
    normalized_id = canonical_av_id(av_id)
    if normalized_id:
        params["av_id"] = normalized_id
    if immutable:
        params["immutable"] = "1"
    return f"/api/proxy/image?{urlencode(params)}"


def public_metadata_item(item: dict[str, Any]) -> dict[str, Any]:
    payload = normalize_image_fields({key: value for key, value in dict(item).items() if not str(key).startswith("_")})
    av_id = canonical_av_id(payload.get("id"))
    cover = normalize_cover_url(str(payload.get("cover") or "").strip())
    if av_id and cover:
        payload["id"] = av_id
        payload["cover"] = cover
        payload["cover_proxy"] = image_proxy_url(cover, av_id, "cover", immutable=metadata_item_released(payload))
    return payload


@dataclass
class MetadataAssets:
    metadata_cache: MetadataCache
    services: ControllerServices

    def remember_dmm_placeholder_cover(self, url: str, placeholder: bool = True) -> None:
        target = normalize_cover_url(str(url or "").strip())
        if not target or "pics.dmm.co.jp/mono/movie/adult/" not in target.lower():
            return
        now = time.time()
        value = bool(placeholder)
        with DMM_PLACEHOLDER_COVER_CACHE_LOCK:
            DMM_PLACEHOLDER_COVER_CACHE[target] = (now, value)
            if len(DMM_PLACEHOLDER_COVER_CACHE) > DMM_PLACEHOLDER_COVER_CACHE_MAX_ENTRIES:
                expired = [
                    key
                    for key, cached in DMM_PLACEHOLDER_COVER_CACHE.items()
                    if now - cached[0] >= DMM_PLACEHOLDER_COVER_CACHE_TTL
                ]
                for key in expired:
                    DMM_PLACEHOLDER_COVER_CACHE.pop(key, None)
                overflow = len(DMM_PLACEHOLDER_COVER_CACHE) - DMM_PLACEHOLDER_COVER_CACHE_MAX_ENTRIES
                if overflow > 0:
                    oldest = sorted(DMM_PLACEHOLDER_COVER_CACHE.items(), key=lambda item: item[1][0])
                    for key, _ in oldest[:overflow]:
                        DMM_PLACEHOLDER_COVER_CACHE.pop(key, None)
        try:
            self.metadata_cache.cache_set("dmm_cover_placeholder", dmm_placeholder_cover_cache_key(target), {"placeholder": value, "checked_at": now}, DMM_PLACEHOLDER_COVER_CACHE_TTL)
        except Exception:
            pass

    def dmm_placeholder_cover_cached(self, url: str) -> bool:
        target = normalize_cover_url(str(url or "").strip())
        if not target or "pics.dmm.co.jp/mono/movie/adult/" not in target.lower():
            return False
        now = time.time()
        with DMM_PLACEHOLDER_COVER_CACHE_LOCK:
            cached = DMM_PLACEHOLDER_COVER_CACHE.get(target)
        if cached and now - cached[0] < DMM_PLACEHOLDER_COVER_CACHE_TTL:
            return cached[1]
        payload = self.metadata_cache.cache_get("dmm_cover_placeholder", dmm_placeholder_cover_cache_key(target))
        if isinstance(payload, dict):
            result = bool(payload.get("placeholder"))
            with DMM_PLACEHOLDER_COVER_CACHE_LOCK:
                DMM_PLACEHOLDER_COVER_CACHE[target] = (now, result)
            return result
        return False

    def annotate_unavailable_cover(self, item: dict[str, Any]) -> dict[str, Any]:
        row = dict(item)
        cover = str(row.get("cover") or row.get("cover_url") or "").strip()
        if cover and self.dmm_placeholder_cover_cached(cover):
            row["cover_unavailable"] = True
            row["cover_unavailable_reason"] = "dmm_noimage"
            row["cover"] = ""
            row["cover_url"] = ""
        return row

    def remember_av_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        av_id = canonical_av_id(item.get("id"))
        if not av_id:
            return {}
        payload = public_metadata_item({**item, "id": av_id})
        existing = self.metadata_cache.cached_av_summary(av_id)
        if existing:
            combined = dict(existing)
            for key, value in payload.items():
                if value not in ("", None, [], {}):
                    combined[key] = value
            payload = combined
        self.metadata_cache.cache_set("av_summary", av_id, payload, METADATA_DETAIL_TTL)
        return payload

    def prewarm_cover_asset(self, item: dict[str, Any]) -> None:
        if not isinstance(item, dict):
            return
        av_id = canonical_av_id(item.get("id"))
        cover = normalize_cover_url(str(item.get("cover") or "").strip())
        if not av_id or not cover:
            return
        service = self.services.subscriptions()
        existing = service.get_asset_cache(av_id, "cover")
        if existing and image_source_rank(str(existing.get("source_url") or "")) >= image_source_rank(cover):
            return
        try:
            self.persist_image_asset(cover, av_id, "cover", metadata_item_released(item))
        except Exception as exc:
            self.services.log("warning", "asset-cache", "封面资产预热失败", {
                "stage": "asset_cache_prewarm_error",
                "av_id": av_id,
                "cover": cover,
                "error": str(exc),
            })

    def schedule_cover_asset_prewarm(self, items: list[dict[str, Any]], *, limit: int = 14) -> None:
        if os.getenv("SUBSCRIPTION_ASSET_PREWARM", "1").strip().lower() in {"0", "false", "no", "off"}:
            return
        selected: list[dict[str, Any]] = []
        safe_limit = max(0, min(40, int(limit or 0)))
        if safe_limit <= 0:
            return
        with asset_prewarm_lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                av_id = canonical_av_id(item.get("id"))
                cover = normalize_cover_url(str(item.get("cover") or "").strip())
                if not av_id or not cover:
                    continue
                key = f"cover:{av_id}"
                existing = self.services.subscriptions().get_asset_cache(av_id, "cover")
                if existing and image_source_rank(str(existing.get("source_url") or "")) >= image_source_rank(cover):
                    continue
                if key in asset_prewarm_pending:
                    continue
                asset_prewarm_pending.add(key)
                selected.append(public_metadata_item(item))
                if len(selected) >= safe_limit:
                    break
        if not selected:
            return

        def worker(batch: list[dict[str, Any]]) -> None:
            for entry in batch:
                key = f"cover:{canonical_av_id(entry.get('id'))}"
                try:
                    self.prewarm_cover_asset(entry)
                finally:
                    with asset_prewarm_lock:
                        asset_prewarm_pending.discard(key)

        threading.Thread(target=worker, args=(selected,), name="asset-cover-prewarm", daemon=True).start()

    def fetch_image_bytes(self, url: str) -> tuple[bytes, str]:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                resp.raise_for_status()
                media_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip() or "image/jpeg"
                if not media_type.lower().startswith("image/"):
                    raise HTTPException(status_code=415, detail="远端资源不是图片")
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > ASSET_IMAGE_MAX_BYTES:
                        raise HTTPException(status_code=413, detail="图片超过本地缓存大小限制")
                    chunks.append(chunk)
        content = b"".join(chunks)
        if dmm_placeholder_image(url, content):
            self.remember_dmm_placeholder_cover(url, True)
            raise HTTPException(status_code=404, detail="DMM 当前只返回占位封面")
        self.remember_dmm_placeholder_cover(url, False)
        return content, media_type

    def dmm_cover_url_is_placeholder(self, url: str) -> bool:
        target = str(url or "").strip().lower()
        if "pics.dmm.co.jp/mono/movie/adult/" not in target:
            return False
        try:
            with httpx.Client(timeout=8, follow_redirects=True) as client:
                response = client.head(str(url), headers={"User-Agent": "Mozilla/5.0"})
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                content_length = int(response.headers.get("content-length") or 0)
                result = content_type.startswith("image/") and 0 < content_length <= 4096
                self.remember_dmm_placeholder_cover(url, result)
                return result
        except Exception:
            return False

    def persist_image_asset(self, url: str, entity_id: str, kind: str, immutable: bool) -> FileResponse:
        if not allowed_external_url(url, IMAGE_PROXY_HOSTS):
            raise HTTPException(status_code=403, detail="只允许代理指定域名图片")
        _, _, data_dir = settings()
        safe_kind = str(kind or "cover").strip().lower()
        entity_id = canonical_av_id(entity_id) if safe_kind == "cover" else safe_asset_stem(entity_id)
        if not entity_id:
            raise HTTPException(status_code=400, detail="entity_id 参数不能为空")
        content, media_type = self.fetch_image_bytes(url)
        digest = hashlib.sha256(content).hexdigest()
        target_dir = data_dir / "subscription-assets" / asset_kind_dir(safe_kind)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{safe_asset_stem(entity_id)}{asset_file_extension(media_type, url)}"
        tmp_path = target_path.with_suffix(f"{target_path.suffix}.tmp")
        tmp_path.write_bytes(content)
        tmp_path.replace(target_path)
        relative_path = str(target_path.relative_to(data_dir))
        asset = self.services.subscriptions().set_asset_cache(
            entity_id,
            safe_kind,
            url,
            relative_path,
            media_type,
            digest,
            len(content),
            immutable=immutable,
        )
        self.services.log("info", "asset-cache", "封面资产已写入本地", {
            "stage": "asset_cache_store",
            "entity_id": entity_id,
            "kind": safe_kind,
            "bytes": len(content),
            "immutable": immutable,
        })
        return FileResponse(
            target_path,
            media_type=asset.get("media_type") or media_type,
            headers=asset_cache_headers(bool(asset.get("immutable"))),
        )

    def persist_media_asset(self, url: str, entity_id: str, immutable: bool) -> FileResponse:
        if not allowed_external_url(url, IMAGE_PROXY_HOSTS):
            raise HTTPException(status_code=403, detail="只允许代理指定域名媒体")
        _, _, data_dir = settings()
        entity_id = canonical_av_id(entity_id) or safe_asset_stem(entity_id)
        if not entity_id:
            raise HTTPException(status_code=400, detail="entity_id 参数不能为空")
        target_dir = data_dir / "subscription-assets" / asset_kind_dir("trailer")
        target_dir.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=45, follow_redirects=True) as client:
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as response:
                media_type = validate_media_response(response, url)
                target_path = target_dir / f"{safe_asset_stem(entity_id)}{asset_file_extension(media_type, url)}"
                tmp_path = target_path.with_suffix(f"{target_path.suffix}.{uuid.uuid4().hex}.tmp")
                digest_builder = hashlib.sha256()
                total = 0
                try:
                    with tmp_path.open("wb") as handle:
                        for chunk in response.iter_bytes():
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > ASSET_MEDIA_MAX_BYTES:
                                raise HTTPException(status_code=413, detail="预告超过本地缓存大小限制")
                            digest_builder.update(chunk)
                            handle.write(chunk)
                    tmp_path.replace(target_path)
                finally:
                    tmp_path.unlink(missing_ok=True)
        digest = digest_builder.hexdigest()
        relative_path = str(target_path.relative_to(data_dir))
        asset = self.services.subscriptions().set_asset_cache(
            entity_id,
            "trailer",
            url,
            relative_path,
            media_type,
            digest,
            total,
            immutable=immutable,
        )
        self.services.log("info", "asset-cache", "预告资产已写入本地", {
            "stage": "asset_cache_store",
            "entity_id": entity_id,
            "kind": "trailer",
            "bytes": total,
            "immutable": immutable,
        })
        return FileResponse(
            target_path,
            media_type=asset.get("media_type") or media_type,
            headers=asset_cache_headers(bool(asset.get("immutable"))),
        )

    def proxy_image(self, url: str = "", av_id: str = "", entity_id: str = "", kind: str = "image", immutable: bool = False) -> Response:
        """代理图片请求；带 entity_id/kind 时会持久化为本地资产。"""
        safe_kind = str(kind or "image").strip().lower()
        normalized_av_id = canonical_av_id(av_id)
        normalized_entity_id = normalized_av_id or (safe_asset_stem(entity_id) if entity_id else "")
        _, _, data_dir = settings()
        if normalized_entity_id:
            asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, safe_kind)
            if asset:
                local = serve_asset_record(data_dir, asset)
                existing_url = str(asset.get("source_url") or "")
                can_upgrade = bool(url) and image_source_rank(url) > image_source_rank(existing_url)
                if local and (not url or existing_url == str(url or "") or (bool(asset.get("immutable")) and not can_upgrade)):
                    return local
        if not url:
            raise HTTPException(status_code=400, detail="url 参数不能为空")
        if not allowed_external_url(url, IMAGE_PROXY_HOSTS):
            raise HTTPException(status_code=403, detail="只允许代理指定域名图片")
        try:
            if normalized_entity_id and safe_kind in {"cover", "actor", "screenshot"}:
                return self.persist_image_asset(url, normalized_entity_id, safe_kind, immutable)
            cache_dir = data_dir / "image-cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
            cache_file = cache_dir / f"{cache_key}.bin"
            meta_file = cache_dir / f"{cache_key}.type"
            cache_ttl = int(os.getenv("IMAGE_PROXY_CACHE_TTL_SECONDS", "2592000"))
            if cache_file.exists() and time.time() - cache_file.stat().st_mtime <= cache_ttl:
                media_type = "image/jpeg"
                if meta_file.exists():
                    media_type = meta_file.read_text(encoding="utf-8").strip() or media_type
                return FileResponse(cache_file, media_type=media_type, headers=asset_cache_headers(False))
            content, media_type = self.fetch_image_bytes(url)
            cache_file.write_bytes(content)
            meta_file.write_text(media_type, encoding="utf-8")
            return Response(
                content=content,
                media_type=media_type,
                headers=asset_cache_headers(False),
            )
        except httpx.HTTPStatusError as exc:
            stale_asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, safe_kind) if normalized_entity_id else None
            if stale_asset:
                local = serve_asset_record(data_dir, stale_asset)
                if local:
                    return local
            raise HTTPException(status_code=exc.response.status_code, detail="图片获取失败") from exc
        except httpx.HTTPError as exc:
            stale_asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, safe_kind) if normalized_entity_id else None
            if stale_asset:
                local = serve_asset_record(data_dir, stale_asset)
                if local:
                    return local
            raise HTTPException(status_code=502, detail=f"图片代理失败: {exc}") from exc

    def proxy_media(self, url: str = "", av_id: str = "", entity_id: str = "", immutable: bool = False) -> Response:
        """代理可直接下载的预告视频，并持久化到本地资产缓存。"""
        normalized_entity_id = canonical_av_id(av_id) or (safe_asset_stem(entity_id) if entity_id else "")
        _, _, data_dir = settings()
        if normalized_entity_id:
            asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, "trailer")
            if asset:
                local = serve_asset_record(data_dir, asset)
                existing_url = str(asset.get("source_url") or "")
                if local and (not url or existing_url == str(url or "") or bool(asset.get("immutable"))):
                    return local
        if not url:
            raise HTTPException(status_code=400, detail="url 参数不能为空")
        if not allowed_external_url(url, IMAGE_PROXY_HOSTS):
            raise HTTPException(status_code=403, detail="只允许代理指定域名媒体")
        try:
            if normalized_entity_id:
                return self.persist_media_asset(url, normalized_entity_id, immutable)
            return stream_media_response(url)
        except httpx.HTTPStatusError as exc:
            stale_asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, "trailer") if normalized_entity_id else None
            if stale_asset:
                local = serve_asset_record(data_dir, stale_asset)
                if local:
                    return local
            raise HTTPException(status_code=exc.response.status_code, detail="媒体获取失败") from exc
        except httpx.HTTPError as exc:
            stale_asset = self.services.subscriptions().get_asset_cache(normalized_entity_id, "trailer") if normalized_entity_id else None
            if stale_asset:
                local = serve_asset_record(data_dir, stale_asset)
                if local:
                    return local
            raise HTTPException(status_code=502, detail=f"媒体代理失败: {exc}") from exc

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/proxy/image", self.proxy_image, methods=["GET"])
        app.add_api_route("/api/proxy/media", self.proxy_media, methods=["GET"])
