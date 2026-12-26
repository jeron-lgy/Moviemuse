"""Rank new releases before acquisition. No file management or library replacement."""
from __future__ import annotations

import math
import re
import unicodedata
from pathlib import PurePosixPath

from ..torrents import mteam_size_mb

DEFAULT_STRATEGY = "智能追新"
EDITIONS = ("LTX", "破解", "流出", "无码", "普通")
_LTX = re.compile(r"(?<![a-z0-9])ltx(?![a-z0-9])")
_CHINESE = re.compile(
    r"中[文简繁雙双]?字(?:幕)?|[简簡繁]中|中文|"
    r"(?<![a-z0-9])(?:chs|cht|zh[-_ ]?(?:cn|tw)|chinese)(?![a-z0-9])|"
    r"(?:(?<=\d)|(?<=ltx))[-_]c(?![a-z0-9])"
)
_NO_CHINESE = re.compile(r"(?:无|無|非|不含|没有|缺|非自带)\s*(?:中[文简繁]?)?字(?:幕)?|(?:无|無|非)中文")
_RELEASE_WORDS = (
    ("LTX", _LTX),
    ("破解", re.compile(r"破解|去[码碼]|(?<![a-z0-9])(?:decensored|decensor|de-mosaic)(?![a-z0-9])")),
    ("流出", re.compile(r"流出|(?<![a-z0-9])leak(?:ed)?(?![a-z0-9])")),
    ("无码", re.compile(r"[无無][码碼]|(?<![a-z0-9])uncensored(?![a-z0-9])")),
)


def _text(value):
    return unicodedata.normalize("NFKC", str(value or "")).lower()


def _seeders(item):
    digits = str(item.get("seeders") or "").strip()
    return int(digits) if re.fullmatch(r"[0-9]{1,10}", digits) else 0


def _profile(item, filename=""):
    labels = item.get("labels") or []
    parts = [item.get("title"), item.get("smallDescr"), filename, *labels]
    text = " ".join(_text(p) for p in parts)
    # Negative or ambiguous text is not positive evidence.
    edition_text = re.sub(r"(?:非|不是|不含|无|無)\s*(?:ltx|破解|流出|[无無][码碼])", " ", text)
    edition = next((name for name, rx in _RELEASE_WORDS if rx.search(edition_text)), "普通")
    chinese = bool(_CHINESE.search(text)) and not _NO_CHINESE.search(text)
    resolution = re.sub(r"\b[a-z]{2,16}-\d{2,8}(?![a-z0-9])", "", text) + " " + _text(item.get("standard"))
    height = next((height for height, pattern in (
        (4320, r"8k|4320p?"), (2160, r"4k|uhd|2160p?"), (1080, r"1080[pi]?|fhd"),
        (720, r"720p?"), (480, r"480p?"),
    ) if re.search(r"(?<![a-z0-9])(?:" + pattern + r")(?![a-z0-9])", resolution)), 0)
    size = mteam_size_mb(item.get("size"))
    return dict(strategy=DEFAULT_STRATEGY, edition=edition, source_chinese=chinese,
                tier=EDITIONS.index(edition)*2 + (1 if chinese else 2),
                height=height, size_mb=size if math.isfinite(size) and size > 0 else 0,
                seeders=_seeders(item))


def rank_releases(items, strategy=None):
    """Subscription filters keep this order. Never prefer an unavailable release."""
    if strategy:
        from .release_policy import rank_key
        return sorted((item for item in items if _seeders(item) >= strategy["minimum_seeders"]),
                      key=lambda item: rank_key(release_profile(item), strategy))
    def key(item):
        p = _profile(item)
        return p["tier"], -p["height"], -p["size_mb"], -p["seeders"], str(item.get("id", ""))
    return sorted((item for item in items if _seeders(item)), key=key)


def release_profile(item, filename=""):
    profile = _profile(item, filename)
    # Do not archive download URLs or the raw site response in the media version.
    def clean(value):
        return re.sub(r"https?://\S+", "", str(value or ""), flags=re.I)[:512]
    return dict(profile, title=clean(item.get("title")), description=clean(item.get("smallDescr")),
                labels=[clean(s) for s in (item.get("labels") or [])[:32]],
                torrent_id=str(item.get("id") or ""), source_filename=PurePosixPath(filename).name,
                standard=clean(item.get("standard")), source_codec=clean(item.get("videoCodec")),
                selected_tier=_profile(item)["tier"])


def archive_source(profile, record, name, size):
    """Record the source, not the re-encoded AV1 or locally generated subtitles."""
    path = PurePosixPath(name)
    return dict(profile, source_filename=path.name, source_bytes=size,
                torrent_hash=record["hash"], source_codec=record["original_codec"],
                width=record.get("original_width"), height=record.get("original_height"),
                source_sha256=record["sha256"])
