"""Opt-in exact duplicate detection. Neither scan nor validation modifies any file."""
from collections import defaultdict
import hashlib
import os

import catalog
import transfers


def eligible(item, st):
    flags = getattr(st, "st_file_attributes", 0)
    return (not item["protected"] and item["size"] > 0
            and not flags & (catalog.CLOUD_ONLY | 0x400)
            and item["detail"] != "快捷方式" and st.st_nlink == 1)


def find(files, snapshot_id, progress):
    by_size = defaultdict(list)
    excluded = 0
    for f in files:
        if f["protected"] or not f["size"] or f["detail"] == "快捷方式":
            excluded += 1
        else:
            by_size[f["size"]].append(f)
    candidates = [f for group in by_size.values() if len(group) > 1 for f in group]
    matches = defaultdict(list)
    errors = []
    for i, item in enumerate(candidates, 1):
        if not progress.begin(i, len(candidates), item["name"]):
            return {"stopped": True}
        path = item["path"]
        try:
            st = os.stat(path, follow_symlinks=False)
            if not eligible(item, st):
                excluded += 1
                continue
            if snapshot_id(path, st) != item["id"]:
                raise OSError("文件已变化")
            digest = hashlib.blake2b(digest_size=32)
            with open(path, "rb") as src:
                while chunk := src.read(1024 * 1024):
                    if progress.cancel.is_set():
                        return {"stopped": True}
                    digest.update(chunk)
            if snapshot_id(path, os.stat(path, follow_symlinks=False)) != item["id"]:
                raise OSError("读取期间文件已变化")
            matches[(item["size"], digest.digest())].append(item)
        except OSError as exc:
            errors.append({"name": item["name"], "error": str(exc)})
    groups = [g for g in matches.values() if len(g) > 1]
    groups.sort(key=lambda g: (len(g) - 1) * g[0]["size"], reverse=True)
    return {"groups": groups, "excluded": excluded, "errors": errors, "stopped": False}


def verify(item, keeper, snapshot_id):
    """Never move a member without a distinct, unchanged, byte-identical reference."""
    def valid(f):
        st = os.stat(f["path"], follow_symlinks=False)
        return eligible(f, st) and snapshot_id(f["path"], st) == f["id"]

    if (not valid(item) or not valid(keeper) or os.path.samefile(item["path"], keeper["path"])
            or not transfers.identical(item["path"], keeper["path"]) or not valid(keeper)):
        raise OSError("保留项或待移入的文件已变化，已跳过")
