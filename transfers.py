"""Filesystem transfer primitives for the local organizer. Never replace an existing name."""
import errno
import os
import shutil
import tempfile


def identical(a, b):
    if os.stat(a).st_size != os.stat(b).st_size:
        return False
    with open(a, "rb") as left, open(b, "rb") as right:
        while True:
            chunk = left.read(1024 * 1024)
            if chunk != right.read(1024 * 1024):
                return False
            if not chunk:
                return True


def identity(path):
    st = os.stat(path, follow_symlinks=False)
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


def _stamp(path):
    st = os.stat(path, follow_symlinks=False)
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino


def _cross_device(exc):
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", 0) == 17


def _check_empty(dst):
    if os.path.lexists(dst):
        raise FileExistsError("目标位置已有同名项目")


def _verify(src, dst, expected):
    """Read back a staged cross-volume move before retiring its only original."""
    dest_stamp = _stamp(dst)
    if (expected != _stamp(src) or os.path.islink(dst) or not identical(src, dst)
            or expected != _stamp(src) or dest_stamp != _stamp(dst)):
        raise OSError("跨盘校验失败或文件已变化，已保留原件")
    return dest_stamp


def _same_staged_file(path, before):
    # NTFS can restore the previous creation time when a name is reused quickly
    # (e.g. immediate undo). The file number and write time survive the rename.
    after = _stamp(path)
    return (after == before or (before[4] != 0 and after[:2] == before[:2]
                                and after[3:] == before[3:]))


def transfer(src, dst, copy=False):
    """Use Windows rename (no replacement) locally. Stage cross-drive copies beside dst."""
    _check_empty(dst)
    if not copy:
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            if not _cross_device(exc):
                raise

    parent = os.path.dirname(dst)
    if os.path.isdir(src):
        if copy:
            raise ValueError("文件夹只支持转移")
        # Preserve the original on failed copies. Never follow nested junctions into
        # another tree when copying a directory between volumes.
        with tempfile.TemporaryDirectory(prefix=".tidy-", dir=parent) as stage:
            tmp = os.path.join(stage, "folder")
            before = _tree_stamp(src)
            shutil.copytree(src, tmp, symlinks=True)
            if _tree_stamp(src) != before:
                raise OSError("转移期间目录内容发生变化，已保留原文件夹")
            copies = {}
            for rel, stamp in before:
                if stamp is not None:
                    copies[rel] = _verify(os.path.join(src, rel), os.path.join(tmp, rel), stamp)
                elif not os.path.isdir(os.path.join(tmp, rel)):
                    raise OSError("目录校验失败，已保留原文件夹")
            _check_empty(dst)
            os.rename(tmp, dst)
        # Remove only the captured entries. A file added during cleanup must survive.
        for rel, stamp in reversed(before):
            path = os.path.join(src, rel)
            copied = os.path.join(dst, rel)
            if stamp is None and os.path.isdir(copied):
                os.rmdir(path)
            elif stamp is not None and _stamp(path) == stamp and _same_staged_file(copied, copies[rel]):
                os.unlink(path)
            else:
                raise OSError("原文件发生变化，已保留目标副本，请检查两处文件")
        os.rmdir(src)
        return

    stamp = _stamp(src)
    fd, tmp = tempfile.mkstemp(prefix=".tidy-", suffix=".tmp", dir=parent)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        if _stamp(src) != stamp or os.stat(tmp).st_size != stamp[0]:
            raise OSError("文件正在写入，已跳过")
        if not copy:
            copied = _verify(src, tmp, stamp)
        _check_empty(dst)
        os.rename(tmp, dst)
        tmp = None
        if not copy:
            try:
                if _stamp(src) != stamp or not _same_staged_file(dst, copied):
                    raise OSError("文件在转移期间发生变化")
                os.unlink(src)
            except OSError as exc:
                raise OSError("目标副本已保留，未移除原件：%s" % exc) from exc
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _tree_stamp(root):
    def raise_error(exc):
        raise exc

    snapshot = []
    for parent, dirs, files in os.walk(root, onerror=raise_error, followlinks=False):
        for name in sorted(dirs + files):
            path = os.path.join(parent, name)
            st = os.stat(path, follow_symlinks=False)
            if os.path.islink(path) or getattr(st, "st_file_attributes", 0) & (0x400 | 0x1000 | 0x40000 | 0x400000):
                raise OSError("文件夹含链接或云端占位文件，请在资源管理器中转移")
            stamp = None if os.path.isdir(path) else _stamp(path)
            snapshot.append((os.path.relpath(path, root), stamp))
    return sorted(snapshot)


def undo_copy(op):
    """Only an untouched app-created duplicate with a byte-identical original is disposable."""
    src, dst = op["src"], op["dst"]
    if (not os.path.isfile(src) or not os.path.isfile(dst) or os.path.islink(src)
            or os.path.islink(dst) or os.path.samefile(src, dst)):
        raise OSError("原件或副本已改变，保留现有文件")
    before = _stamp(src), _stamp(dst)
    if (not op.get("identity") or identity(dst) != op["identity"]
            or not identical(src, dst) or before != (_stamp(src), _stamp(dst))
            or identity(dst) != op["identity"]):
        raise OSError("原件与副本不一致或已被替换，保留现有文件")
    os.unlink(dst)
