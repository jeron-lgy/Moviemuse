"""Directory-relative, journalled retirement of an independent standard work video only."""
from __future__ import annotations

import ctypes
import errno
import os
import re
import stat

from . import standard
from .instant_play import _directory
from .playback_metadata import check_number
from .standard import require


def _stamp(info, links=1):
    require(stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_nlink == links
            and info.st_ino > 0, "文件类型或硬链接数不符")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_uid]


def _folder(product):
    _directory(product.parent)
    info = product.parent.lstat()
    require(info.st_uid == os.geteuid() and info.st_ino and not info.st_mode & stat.S_IWOTH
            and os.access(product.parent, os.W_OK | os.X_OK), "工作目录归属或权限异常")
    return [info.st_dev, info.st_ino]


def _hidden(journal):
    nonce = journal.get("nonce", "")
    require(re.fullmatch("[0-9a-f]{32}", nonce), "清理事务编号无效")
    return ".moviemuse-release-" + nonce


def _exists(path, *, fd=None):
    # Never interpret a disconnected mount or a permissions error as successful retirement.
    try:
        os.stat(path, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _staging_pair(product, journal):
    if journal.get("phase") != "releasing" or journal.get("link_stage") is not True:
        return False
    hidden = product.with_name(_hidden(journal))
    if not _exists(hidden):
        return False
    pair = _stamp(product.lstat(), 2)
    require(pair == _stamp(hidden.lstat(), 2), "暂存链接与工作副本不一致")
    _same_work(pair, journal["work"], renamed=True)
    return True


def locations(job, journal):
    slot, product = standard.paths(job)
    if journal.get("phase") not in {"releasing", "staged", "released"}:
        return slot, product, product
    hidden = product.with_name(_hidden(journal))
    require(_folder(product) == journal["folder"], "清理期间工作目录已变化")
    if _exists(product):
        require(journal["phase"] == "releasing" and (not _exists(hidden) or _staging_pair(product, journal)),
                "工作副本已重新出现")
        return slot, product, product
    if _exists(hidden):
        require(journal["phase"] != "released", "发现异常的中间文件")
        return slot, product, hidden
    require(journal["phase"] in {"staged", "released"}, "未完成移交且工作副本缺失")
    return slot, product, None


def check_files(job, journal, *, deep):
    slot, product, current = locations(job, journal)
    record, change = job["record"], job["change"]
    require(record["source"] == str(slot.source) and record["path"] == str(slot.target)
            and record["run"] == job["run"] and record["hash"] == job["hash"], "文件归属与任务不一致")
    _directory(slot.source.parent)
    _directory(slot.target.parent)
    marker = slot.target.parent / ".moviemuse-owner"
    owner = _stamp(marker.lstat())
    require(owner[2] == 32 and owner[5] == os.geteuid() and marker.read_text("ascii") == record["owner"],
            "播放目录归属标记不符")
    check_number(slot.target)
    caption = slot.target.with_suffix(".zh-CN.srt")
    def snapshot():
        paired = current == product and _staging_pair(product, journal)
        return dict(folder=_folder(product), work=_stamp(current.lstat(), 2 if paired else 1) if current else None,
                    source=_stamp(slot.source.lstat()), library=_stamp(slot.target.lstat()),
                    subtitle=_stamp(caption.lstat()), owner=_stamp(marker.lstat()))
    seen = snapshot()
    require(seen["source"][2] == job["size"] and seen["library"][2] == job["product_size"]
            and seen["library"][5] == os.geteuid() and seen["owner"] == owner
            and seen["subtitle"][2] < 32 * 1024 * 1024
            and standard.output_digest(caption) == change["subtitle_digest"], "原片、播放版或字幕不符")
    work = seen["work"]
    if work:
        require(work[2] == job["product_size"] and work[:2] not in (seen["library"][:2], seen["source"][:2]),
                "工作副本与播放版或原片未隔离")
        if journal.get("phase") in {"releasing", "staged"}:
            _same_work(work, journal["work"], renamed=current != product or _staging_pair(product, journal))
        if deep:
            require(standard.output_digest(current) == change["digest"], "工作副本内容摘要不一致")
    if deep:
        require(standard.output_digest(slot.target) == change["digest"], "播放版内容摘要不一致")
    require(snapshot() == seen, "核对期间文件已变化")
    return seen


def _same_work(stamp, expected, *, renamed):
    # Renaming changes ctime. Compare the open descriptor, device, inode, uid, size and mtime.
    require(stamp == expected or (renamed and stamp[:4] == expected[:4] and stamp[5] == expected[5]),
            "工作副本身份变化，保留文件")


def _try_rename(fd, source, target):
    # Unraid shfs may reject RENAME_NOREPLACE even for a move in the same directory.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        return False
    if rename(fd, os.fsencode(source), fd, os.fsencode(target), 1) == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        return False
    raise OSError(code, "独占重命名未完成")


def _move_exclusive(fd, source, target, journal, link_stage):
    if not journal.get("link_stage") and _try_rename(fd, source, target):
        return
    link_stage()


def retire(job, journal, checkpoint, guard):
    """Called only after content proof, durable intent, and an authenticated Worker handoff."""
    import fcntl

    require(journal["phase"] in {"releasing", "staged"}, "缺少清理授权记录")
    _, product, current = locations(job, journal)
    require(journal["run"] == job["run"] and journal["task"] == job["task"]
            and journal["digest"] == job["change"]["digest"], "清理凭据不符")
    if not current:
        return
    name = _hidden(journal)
    fd = os.open(product.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        folder = os.fstat(fd)
        require([folder.st_dev, folder.st_ino] == journal["folder"], "工作目录变化")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        handle = os.open(current.name, flags, dir_fd=fd)
        try:
            def compare(entry, renamed, links=1):
                require(_folder(product) == journal["folder"], "工作目录变化")
                info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                stamp = _stamp(os.fstat(handle), links)
                require(stamp == _stamp(info, links), "文件身份变化")
                _same_work(stamp, journal["work"], renamed=renamed)
                return stamp

            def link_stage():
                nonlocal handle
                if not journal.get("link_stage"):
                    journal["link_stage"] = True
                    checkpoint("releasing")
                if not _exists(name, fd=fd):
                    guard()
                    compare(product.name, False)
                    os.link(product.name, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                    os.fsync(fd)
                guard()
                pair = compare(name, True, 2)
                require(pair == compare(product.name, True, 2), "暂存链接已变化")
                # shfs keeps an unlinked open name alive as .fuse_hidden*. Transfer the
                # pin to the verified second name before unlinking the first one.
                target = os.open(name, flags, dir_fd=fd)
                try:
                    require(_stamp(os.fstat(target), 2) == pair, "暂存文件已变化")
                except BaseException:
                    os.close(target)
                    raise
                old, handle = handle, target
                os.close(old)
                guard()
                require(compare(name, True, 2) == pair == compare(product.name, True, 2), "暂存链接已变化")
                os.unlink(product.name, dir_fd=fd)

            guard()
            paired = current == product and _staging_pair(product, journal)
            compare(current.name, current != product or paired, 2 if paired else 1)
            if current == product:
                _move_exclusive(fd, product.name, name, journal, link_stage)
                os.fsync(fd)
            stamp = compare(name, True)
            require(not _exists(product.name, fd=fd), "工作输出已重新出现")
            checkpoint("staged")
            guard()
            require(compare(name, True) == stamp and not _exists(product.name, fd=fd), "暂存文件变化")
            os.unlink(name, dir_fd=fd)
        finally:
            os.close(handle)
        os.fsync(fd)
    finally:
        os.close(fd)
