"""Plan subtitle preservation before recycling any duplicate playback file."""
import os
from pathlib import Path

from .media_clients import check
from .media_recycle import inside, related, stamp, straight, subtitle_digest
from .scanner import VIDEO_EXTS

SUBTITLES = {".srt", ".vtt", ".ssa", ".ass", ".idx", ".sub", ".sup"}


def plan_subtitles(files, card, keep, inv):
    incoming = [Path(f["path"]) for f in files if Path(f["path"]).suffix.lower() in SUBTITLES]
    if not incoming:
        return []
    check(keep, "多个版本保留，无法确定字幕接收版，请只选一个保留版")
    video, target = Path(card["path"]), Path(keep["path"])
    check(inside(target, inv.roots) and not inside(target, [inv.trash]), "字幕接收版不在播放目录")
    straight(target)
    check(not inv.playing.intersection(keep["ids"]), "字幕接收版正在播放")
    check(not keep.get("shared") and not keep["links"] and stamp(target)["links"] == 1,
          "字幕接收版存在共用条目或硬链接")
    # A single-file seed may have independent sidecars. Never write into a torrent directory.
    check(not any(inv.managed.get(p) for p in target.parents), "字幕接收目录由 qB 管理")
    same_video = bool(card.get("sha256") and card["sha256"] == keep.get("sha256")
                      and card["size"] == keep["size"])
    timed = card.get("ticks") and keep.get("ticks") and abs(card["ticks"] - keep["ticks"]) <= 10_000_000
    existing = {p.name.casefold():p for p, _ in related(target, "播放版") if p.suffix.lower() in SUBTITLES}
    peers = {p.name.casefold() for p in target.parent.iterdir()}
    shared_stem = any(name != target.name.casefold() and Path(name).suffix in VIDEO_EXTS
                      and Path(name).stem == target.stem.casefold() for name in peers)
    try:
        max_name = os.pathconf(target.parent, "PC_NAME_MAX")
    except (AttributeError, OSError, ValueError):
        max_name = 255
    result = []
    for src in incoming:
        digest = subtitle_digest(src)
        suffix = src.name[len(video.stem):]
        alt = target.stem + ".mm-" + card["key"][:12] + suffix
        dest = target.parent / alt
        # Never attach an unpaired bitmap index, guess a timeline or use a default/forced flag.
        archive = (shared_stem or not (same_video or timed) or src.suffix.lower() in {".idx", ".sub"}
                   or suffix.count(".") > 4 or len(os.fsencode(alt)) > max_name
                   or {"forced", "default"}.intersection(suffix.casefold().split(".")))
        mode = "archive" if archive else "attach"
        if archive:
            dest = target.parent / ".moviemuse-subtitles" / keep["key"] / card["key"] / src.name
        elif same_video and keep.get("versions") == 2 and (target.stem + suffix).casefold() not in peers:
            dest = target.parent / (target.stem + suffix)
        # Only reuse a matching subtitle of the same type and language, on the retained video.
        current = None
        for name in (target.stem + suffix, alt) if not archive else ():
            found = existing.get(name.casefold())
            if found and found != src and subtitle_digest(found) == digest:
                current = stamp(found)
                mode, dest = "reuse", found
                break
        straight(dest)
        check(not any(inv.managed.get(p) for p in (dest, *dest.parents)), "字幕路径由 qB 使用")
        if mode != "reuse":
            check(not dest.exists() and (dest.parent != target.parent or dest.name.casefold() not in peers),
                  "迁移字幕目标已存在，未覆盖")
        check(src != dest and not any(d["target"].casefold() == str(dest).casefold() for d in result),
              "字幕名称冲突")
        result.append(dict(source=str(src), target=str(dest), action=mode, sha256=digest, existing=current))
    return result
