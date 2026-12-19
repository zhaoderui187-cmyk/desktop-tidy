"""Exercise a real Win32 widget using only an isolated temporary desktop.

The benchmark measures frame submission, not scanout. Leave the test window alone
while it runs. No physical pointer movement, real desktop writes or third-party imports.
"""
import argparse
import ctypes as c
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import threading
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import widget as w

clock = time.perf_counter


class Memory(c.Structure):
    _fields_ = [("cb", c.c_ulong), ("faults", c.c_ulong)] + [
        (key, c.c_size_t) for key in (
            "peak", "working", "pagedPeak", "paged", "nonPagedPeak", "nonPaged",
            "pagefile", "pagefilePeak", "private")]


def memory():
    counters = Memory()
    counters.cb = c.sizeof(counters)
    if not c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1), c.byref(counters), counters.cb):
        raise c.WinError()
    return {key + "_MiB": round(getattr(counters, key) / 1048576, 2) for key in ("working", "private")}


def timings(frames):
    def percentiles(data):
        data = sorted(data)
        return {"median": round(median(data), 2),
                "p95": round(data[int((len(data) - 1) * .95)], 2),
                "max": round(data[-1], 2)}
    return {"frames": len(frames),
            "interval_ms": percentiles([(b[0] - a[0]) * 1000 for a, b in zip(frames, frames[1:])]),
            "render_ms": percentiles([duration * 1000 for _, duration in frames])}


class Probe(w.Widget):
    def __init__(self, *args):
        super().__init__(*args, custom=True)
        self.frames = []
        self.snapshots = 0

    def _present(self):
        start = clock()
        super()._present()
        self.frames.append((start, clock() - start))

    def _index_ready(self):
        super()._index_ready()
        self.snapshots += 1

    def _open(self, path):
        raise AssertionError("The benchmark should not open files")

    _reveal = _open


def wait_for(condition, seconds=8):
    due = clock() + seconds
    while not condition():
        if clock() > due:
            raise TimeoutError("No response at line %d" % condition.__code__.co_firstlineno)
        time.sleep(.008)


def drive(window, total, idle, result):
    view = window.view

    def send(msg, wp=0, x=130, y=126):
        xy = round(x * window.s) | (round(y * window.s) << 16)
        w.user32.PostMessageW(window.hwnd, msg, wp, xy)

    try:
        wait_for(lambda: view.counts == (total, 2) and view.backdrop and not window.anim_on)
        result.update(dpi_scale=window.s, files=total)
        extra = Path(window.desktop) / "新增文档.pdf"
        start = clock()
        extra.touch()
        wait_for(lambda: view.counts == (total + 1, 2))
        result["notify_ms"] = round(1000 * (clock() - start), 2)
        wait_for(lambda: not window.anim_on)
        index = len(window.frames)
        send(w.WM_MOUSEMOVE)
        send(w.WM_LBUTTONDOWN, 1)
        time.sleep(.04)
        send(w.WM_LBUTTONUP)
        wait_for(lambda: view.expanded == "PDF" and not window.anim_on)
        result["expand"] = timings(window.frames[index:])
        index = len(window.frames)
        for _ in range(9):
            send(w.WM_MOUSEWHEEL, (65536 - 120) << 16, y=290)
            time.sleep(.066)
        wait_for(lambda: view.scroll > 500 and not window.anim_on)
        result["scroll"] = timings(window.frames[index:])
        result["visible"] = memory()
        if window.tray and window.tray.ready:
            w.user32.PostMessageW(window.hwnd, w.WM_APP_TRAY, 1, w.WM_LBUTTONUP)
            wait_for(lambda: window.hidden and view._out is None)
            result["tray"] = memory()
            index = len(window.frames)
            w.user32.PostMessageW(window.hwnd, w.WM_APP_TRAY, 1, w.WM_LBUTTONUP)
            wait_for(lambda: not window.hidden and len(window.frames) >= index + 2 and not window.anim_on)
        time.sleep(.6)  # Account for a late mouse-leave or a wallpaper update.
        wait_for(lambda: not window.anim_on)
        index, scans = len(window.frames), window.snapshots
        start, cpu = clock(), time.process_time()
        time.sleep(idle)
        result["idle"] = dict(memory(), seconds=idle,
                              one_core_pct=round(100 * (time.process_time() - cpu) / (clock() - start), 3),
                              frames=len(window.frames) - index, updates=window.snapshots - scans)
    except Exception:
        result["error"] = traceback.format_exc()
    finally:
        w.user32.PostMessageW(window.hwnd, w.WM_CLOSE, 0, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=89)
    parser.add_argument("--idle-seconds", type=float, default=5)
    args = parser.parse_args()
    if not 40 <= args.files <= 50000 or args.idle_seconds <= 0:
        parser.error("use 40–50000 files and a positive idle interval")
    w.user32.SetProcessDPIAware()
    w.gdiplus_start()
    with tempfile.TemporaryDirectory() as tmp:
        desktop, data = Path(tmp) / "desktop", Path(tmp) / "profile"
        for directory in (desktop, data, desktop / "工作", desktop / "设计"):
            directory.mkdir()
        for ext in ("pptx", "docx", "xlsx", "png", "lnk", "7z"):
            (desktop / ("测试." + ext)).touch()
        for number in range(args.files - 6):
            (desktop / ("Slide %05d.pdf" % number)).touch()
        probe = Probe(str(desktop), str(data))
        probe._place_initial({})
        probe._create_window()
        probe.thread.start()
        result = {}
        driver = threading.Thread(target=drive, args=(probe, args.files, args.idle_seconds, result), daemon=True)
        driver.start()
        probe.run()
        driver.join(2)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if "idle" in result and not probe.index.is_alive() else 1


if __name__ == "__main__":
    sys.exit(main())
