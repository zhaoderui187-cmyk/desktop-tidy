"""Windows change notifications and immutable UI snapshots for Desktop Tidy."""
import ctypes as c
from ctypes import wintypes as wt
import json
import os
import threading
import time

from catalog import group_signature, scan_desktop, rule_map


def _bind(name, result, *args):
    fn = getattr(_kernel, name)
    fn.restype, fn.argtypes = result, args
    return fn


_kernel = c.WinDLL("kernel32", use_last_error=True)
_event = _bind("CreateEventW", wt.HANDLE, c.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
_signal = _bind("SetEvent", wt.BOOL, wt.HANDLE)
_close = _bind("CloseHandle", wt.BOOL, wt.HANDLE)
_watch = _bind("FindFirstChangeNotificationW", wt.HANDLE, wt.LPCWSTR, wt.BOOL, wt.DWORD)
_rearm = _bind("FindNextChangeNotification", wt.BOOL, wt.HANDLE)
_cancel = _bind("FindCloseChangeNotification", wt.BOOL, wt.HANDLE)
_wait = _bind("WaitForMultipleObjects", wt.DWORD, wt.DWORD, c.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD)
_INVALID = c.c_void_p(-1).value
_TIMEOUT = 258
# FILE_NAME, DIR_NAME, ATTRIBUTES, SIZE and LAST_WRITE. Never recurse.
_FILTER = 0x1F


def load_options(data_dir, public):
    try:
        with open(os.path.join(data_dir, "settings.json"), encoding="utf8") as file:
            settings = json.load(file)
        return public if settings.get("include_public") is True else "", rule_map(settings.get("rules"))
    except (OSError, ValueError, AttributeError):
        return "", {}


def display_groups(groups, order, favorites, page, query=""):
    """Build a display projection of the last scan, never mutate a previously sent list."""
    folders = len(groups["文件夹"])
    counts = (sum(map(len, groups.values())) - folders, folders)
    if page == "search":
        words = query.casefold().split()
        matches = []
        if words:
            for key, items in groups.items():
                for item in items:
                    text = (item["name"] + " " + key).casefold()
                    if all(term in text for term in words):
                        matches.append(item)
        groups = {"搜索结果": matches}
    elif page == "recent":
        import heapq
        groups = {"最近修改": heapq.nlargest(
            30, (f for items in groups.values() for f in items if not f["folder"]),
            key=lambda f: (f["mtime"], f["name"]))}
    elif page == "favorites":
        keys = {os.path.normcase(path) for path in favorites}
        groups = {"我的收藏": [f for items in groups.values() for f in items
                              if os.path.normcase(f["path"]) in keys]}
    if page != "recent":
        if order == "name" and page in ("favorites", "search"):
            next(iter(groups.values())).sort(key=lambda f: f["name"].casefold())
        elif order in ("size", "mtime"):
            groups = {k: sorted(items, key=lambda f: f[order], reverse=True)
                      for k, items in groups.items()}
    return groups, counts, group_signature(groups)


class DesktopWatch(threading.Thread):
    """One worker, one pending result. Changes during a scan are observed on the next wait."""

    def __init__(self, desktop, public, data_dir, notify):
        super().__init__(name="desktop-index", daemon=True)
        self.desktop, self.public, self.data_dir = desktop, public, data_dir
        self.notify = notify
        self.lock = threading.Lock()
        self.wake = _event(None, False, False, None)
        if not self.wake:
            raise c.WinError(c.get_last_error())
        self.options = ("name", (), "all", "")
        self.rescan = True
        self.revision = 0
        self.stopped = False
        self.result = None

    def request(self, order, favorites, page, query="", refresh=False):
        with self.lock:
            self.options = (order, tuple(favorites), page, query)
            self.rescan |= refresh
            self.revision += 1
            if self.wake:
                _signal(self.wake)

    def stop(self):
        with self.lock:
            self.stopped = True
            if self.wake:
                _signal(self.wake)

    def take(self):
        with self.lock:
            latest, self.result = self.result, None
            return latest if latest and latest[0] == self.revision else None

    def run(self):
        handles = {}
        cache = {}
        index = opts = None
        dirty = True
        last = None
        # Coalesce bursts but cap the wait during long copies.
        due = deadline = time.monotonic()
        retry = float("inf")
        try:
            while True:
                with self.lock:
                    if self.stopped:
                        break
                now = time.monotonic()
                if now >= min(due, retry):
                    with self.lock:
                        revision, options = self.revision, self.options
                        dirty |= self.rescan
                        self.rescan = False
                    public, rules = load_options(self.data_dir, self.public)
                    roots = {self.desktop, self.data_dir}
                    if public:
                        roots.add(public)
                    for root in set(handles) - roots:
                        _cancel(handles.pop(root))
                    for root in roots - set(handles):
                        h = _watch(root, False, _FILTER)
                        if h and h != _INVALID:
                            handles[root] = h
                    retry_at_start = retry
                    retry = now + 10 if len(handles) != len(roots) else float("inf")
                    try:
                        if dirty or now >= retry_at_start or index is None or opts != (public, rules):
                            index = scan_desktop(self.desktop, public, cache, rules)
                            opts = (public, rules)
                            dirty = False
                        groups, counts, sig = display_groups(index, *options)
                        error = None
                    except Exception as exc:
                        groups, counts, sig = {}, (0, 0), ()
                        retry = now + 10
                        error = str(exc)
                    stamp = (revision, counts, sig, error, rules)
                    if last != stamp:
                        with self.lock:
                            if self.stopped:
                                break
                            if self.revision == revision:
                                self.result = revision, groups, counts, sig, error
                                last = stamp
                                self.notify()
                    due = deadline = float("inf")
                keys = list(handles)
                array = (wt.HANDLE * (len(keys) + 1))(self.wake, *handles.values())
                delay = min(due, retry) - time.monotonic()
                timeout = 0xFFFFFFFF if delay == float("inf") else max(0, int(delay * 1000 + 1))
                triggered = _wait(len(array), array, False, timeout)
                if triggered == 0:
                    due = time.monotonic()
                elif triggered == _TIMEOUT:
                    continue
                elif 1 <= triggered < len(array):
                    key = keys[triggered - 1]
                    # Re-read settings, but don't enumerate the desktop just because
                    # the widget saved a position or the center updated its journal.
                    dirty |= key != self.data_dir or key in (self.desktop, self.public)
                    if not _rearm(handles[key]):
                        _cancel(handles.pop(key))
                    now = time.monotonic()
                    deadline = min(deadline, now + .55)
                    due = min(deadline, now + .12)
                else:
                    # A disconnected network share can invalidate a notification handle.
                    for h in handles.values():
                        _cancel(h)
                    handles.clear()
                    retry = time.monotonic() + 5
        finally:
            for h in handles.values():
                _cancel(h)
            with self.lock:
                _close(self.wake)
                self.wake = None
