#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Desktop Tidy Widget - iOS-style Liquid Glass desktop widget.

Pure Python standard library (ctypes + Win32 + GDI+), no tkinter, no third-party
packages. It is a single layered window that draws a translucent "liquid glass"
card. By default only the wallpaper is sampled. Live screen blur is opt-in.

Click a category pill (PDF / PPT / ...) to expand its file list. Click a file
to open it, or the folder button to reveal it in Explorer. Drag the header to
move the widget. Right-click for a small menu.
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import subprocess
import sys
import threading
import time
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from desktop_watch import DesktopWatch
import win_shell
import catalog as core
from catalog import CATS as FILE_CATS, group_signature, scan_desktop

CATS = FILE_CATS + [
    ("搜索结果", "ALL", "#78BFFF", "#456DD9", set()),
    ("我的收藏", "FAV", "#FFCA6B", "#EB8830", set()),
    ("最近修改", "NEW", "#58D9CA", "#169D9A", set()),
]
COLORS = {name: (rgb1, rgb2) for name, _, rgb1, rgb2, _ in FILE_CATS}

APP_ID = "desktop-tidy-widget"

# ---------------------------------------------------------------- design tokens (logical px @ 96 dpi)
CARD_W_DEFAULT = 396
COMPACT_W, COMPACT_H = 340, 438
F_PAD_X = 18            # transparent margin around the card (room for the soft shadow)
F_PAD_TOP = 14
F_PAD_BOTTOM = 26
F_R_CARD = 32           # card corner radius (continuous-curvature squircle)
F_HEADER_H = 86
F_ROW_INSET = 12
F_ROW_H = 54
F_ROW_GAP = 7
F_ROW_R = 22
F_BADGE = 36
F_BADGE_R = 12
F_FILE_H = 46
F_LIST_PAD = 6
F_LIST_GAP = 5
F_LIST_R = 24
F_FOOTER_H = 56
F_SHADOW_DY = 9
F_MIN_ROWS_H = 110
F_MAX_CARD_H = 680     # preferred cap; reduced automatically near the screen bottom

FONT_UI = "Microsoft YaHei UI"
FONT_NUM = "Segoe UI Semibold"
FONT_BADGE = "Segoe UI"
FONT_ICON = "Segoe Fluent Icons" if sys.getwindowsversion().build >= 22000 else "Segoe MDL2 Assets"

ICON_REFRESH = 0xE72C
ICON_PIN = 0xE718
ICON_CLOSE = 0xE8BB
ICON_FOLDER = 0xE8B7
ICON_FILE = 0xE7C3

# ---------------------------------------------------------------- small helpers

def fmt_size(num):
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return "%d B" % int(value) if unit == "B" else "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%d B" % num


def fmt_time(ts):
    t = time.localtime(ts)
    now = time.time()
    lt = time.localtime(now)
    if (t.tm_year, t.tm_yday) == (lt.tm_year, lt.tm_yday):
        return "今天 %02d:%02d" % (t.tm_hour, t.tm_min)
    prev = time.localtime(now - 86400)
    if (t.tm_year, t.tm_yday) == (prev.tm_year, prev.tm_yday):
        return "昨天 %02d:%02d" % (t.tm_hour, t.tm_min)
    if t.tm_year == lt.tm_year:
        return "%02d-%02d %02d:%02d" % (t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min)
    return "%04d-%02d-%02d" % (t.tm_year, t.tm_mon, t.tm_mday)


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


# ================================================================ Win32 / GDI+ bindings (ctypes)

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdiplus = ctypes.WinDLL("gdiplus")

VP = ctypes.c_void_p


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM), ("lParam", wt.LPARAM),
                ("time", wt.DWORD), ("pt", POINT), ("lPrivate", wt.DWORD)]


class RectF(ctypes.Structure):
    _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float), ("Width", ctypes.c_float), ("Height", ctypes.c_float)]


class PointF(ctypes.Structure):
    _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float)]


class ColorMatrix(ctypes.Structure):
    _fields_ = [("m", ctypes.c_float * 25)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class GdiplusStartupInput(ctypes.Structure):
    _fields_ = [("GdiplusVersion", ctypes.c_uint32), ("DebugEventCallback", VP),
                ("SuppressBackgroundThread", ctypes.c_int), ("SuppressExternalCodecs", ctypes.c_int)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("dwFlags", wt.DWORD), ("hwndTrack", wt.HWND), ("dwHoverTime", wt.DWORD)]


def _proto(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


_proto(user32, "SetProcessDPIAware", wt.BOOL)
_proto(user32, "GetDC", wt.HDC, wt.HWND)
_proto(user32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
_proto(user32, "DefWindowProcW", ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_proto(user32, "RegisterClassW", wt.ATOM, ctypes.c_void_p)
_proto(user32, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, VP)
_proto(user32, "DestroyWindow", wt.BOOL, wt.HWND)
_proto(user32, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int)
_proto(user32, "UpdateWindow", wt.BOOL, wt.HWND)
_proto(user32, "LoadCursorW", wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p)
_proto(user32, "SetCursor", wt.HANDLE, wt.HANDLE)
_proto(user32, "GetCursorPos", wt.BOOL, ctypes.POINTER(POINT))
_proto(user32, "GetMessageW", ctypes.c_int, ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT)
_proto(user32, "PeekMessageW", wt.BOOL, ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
_proto(user32, "TranslateMessage", wt.BOOL, ctypes.POINTER(MSG))
_proto(user32, "DispatchMessageW", ctypes.c_ssize_t, ctypes.POINTER(MSG))
_proto(user32, "PostQuitMessage", None, ctypes.c_int)
_proto(user32, "SetTimer", ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, VP)
_proto(user32, "KillTimer", wt.BOOL, wt.HWND, ctypes.c_size_t)
_proto(user32, "SetCapture", wt.HWND, wt.HWND)
_proto(user32, "ReleaseCapture", wt.BOOL)
_proto(user32, "TrackMouseEvent", wt.BOOL, ctypes.POINTER(TRACKMOUSEEVENT))
_proto(user32, "GetDpiForSystem", wt.UINT)
_proto(user32, "UpdateLayeredWindow", wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
       wt.HDC, ctypes.POINTER(POINT), wt.DWORD, ctypes.POINTER(BLENDFUNCTION), wt.DWORD)
_proto(user32, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
_proto(user32, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_proto(user32, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(RECT))
_proto(user32, "GetForegroundWindow", wt.HWND)
_proto(user32, "BeginPaint", wt.HDC, wt.HWND, ctypes.c_void_p)
_proto(user32, "EndPaint", wt.BOOL, wt.HWND, ctypes.c_void_p)
_proto(user32, "FindWindowW", wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
_proto(user32, "MessageBoxW", ctypes.c_int, wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT)
_proto(user32, "SystemParametersInfoW", wt.BOOL, wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT)
_proto(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
_proto(user32, "FillRect", ctypes.c_int, wt.HDC, ctypes.POINTER(RECT), wt.HBRUSH)
_proto(user32, "SetForegroundWindow", wt.BOOL, wt.HWND)
_proto(user32, "CreatePopupMenu", wt.HMENU)
_proto(user32, "AppendMenuW", wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
_proto(user32, "TrackPopupMenu", ctypes.c_int, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p)
_proto(user32, "DestroyMenu", wt.BOOL, wt.HMENU)
_proto(user32, "GetMonitorInfoW", wt.BOOL, wt.HANDLE, ctypes.c_void_p)
_proto(user32, "MonitorFromWindow", wt.HANDLE, wt.HWND, wt.DWORD)
_proto(user32, "MonitorFromPoint", wt.HANDLE, POINT, wt.DWORD)

_proto(gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_proto(gdi32, "DeleteDC", wt.BOOL, wt.HDC)
_proto(gdi32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT,
       ctypes.POINTER(VP), wt.HANDLE, wt.DWORD)
_proto(gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_proto(gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
_proto(gdi32, "BitBlt", wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC,
       ctypes.c_int, ctypes.c_int, wt.DWORD)
_proto(gdi32, "GdiFlush", wt.BOOL)

_proto(kernel32, "GetModuleHandleW", wt.HINSTANCE, wt.LPCWSTR)

_proto(user32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_proto(user32, "IsWindowVisible", wt.BOOL, wt.HWND)
_proto(user32, "GetKeyState", ctypes.c_short, ctypes.c_int)
_proto(gdi32, "GetDeviceCaps", ctypes.c_int, wt.HDC, ctypes.c_int)
_proto(kernel32, "CreateMutexW", wt.HANDLE, VP, wt.BOOL, wt.LPCWSTR)
try:
    winmm = ctypes.WinDLL("winmm")
    _proto(winmm, "timeBeginPeriod", ctypes.c_uint, ctypes.c_uint)
    _proto(winmm, "timeEndPeriod", ctypes.c_uint, ctypes.c_uint)
except OSError:
    winmm = None
try:
    dwmapi = ctypes.WinDLL("dwmapi")
    _proto(dwmapi, "DwmFlush", ctypes.c_long)
except OSError:
    dwmapi = None

# GDI+
_g = gdiplus
_proto(_g, "GdiplusStartup", ctypes.c_int, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GdiplusStartupInput), VP)
_proto(_g, "GdiplusShutdown", None, ctypes.c_size_t)
_proto(_g, "GdipCreateBitmapFromScan0", ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, VP, ctypes.POINTER(VP))
_proto(_g, "GdipCreateBitmapFromFile", ctypes.c_int, wt.LPCWSTR, ctypes.POINTER(VP))
_proto(_g, "GdipGetImageGraphicsContext", ctypes.c_int, VP, ctypes.POINTER(VP))
_proto(_g, "GdipDeleteGraphics", ctypes.c_int, VP)
_proto(_g, "GdipDisposeImage", ctypes.c_int, VP)
_proto(_g, "GdipGraphicsClear", ctypes.c_int, VP, ctypes.c_uint)
_proto(_g, "GdipSetSmoothingMode", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetPixelOffsetMode", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetTextRenderingHint", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetInterpolationMode", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetCompositingQuality", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetCompositingMode", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipCreateSolidFill", ctypes.c_int, ctypes.c_uint, ctypes.POINTER(VP))
_proto(_g, "GdipCreateLineBrushFromRectWithAngle", ctypes.c_int, ctypes.POINTER(RectF), ctypes.c_uint, ctypes.c_uint, ctypes.c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipSetLinePresetBlend", ctypes.c_int, VP, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_float), ctypes.c_int)
_proto(_g, "GdipCreatePen1", ctypes.c_int, ctypes.c_uint, ctypes.c_float, ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipCreatePen2", ctypes.c_int, VP, ctypes.c_float, ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipSetPenLineJoin", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetPenStartCap", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetPenEndCap", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipCreatePath", ctypes.c_int, ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipAddPathArc", ctypes.c_int, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipAddPathLine", ctypes.c_int, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipAddPathEllipse", ctypes.c_int, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipClosePathFigure", ctypes.c_int, VP)
_proto(_g, "GdipFillPath", ctypes.c_int, VP, VP, VP)
_proto(_g, "GdipDrawPath", ctypes.c_int, VP, VP, VP)
_proto(_g, "GdipFillEllipse", ctypes.c_int, VP, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipFillRectangle", ctypes.c_int, VP, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipSetClipPath", ctypes.c_int, VP, VP, ctypes.c_int)
_proto(_g, "GdipSetClipRect", ctypes.c_int, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_int)
_proto(_g, "GdipResetClip", ctypes.c_int, VP)
_proto(_g, "GdipSaveGraphics", ctypes.c_int, VP, ctypes.POINTER(ctypes.c_size_t))
_proto(_g, "GdipRestoreGraphics", ctypes.c_int, VP, ctypes.c_size_t)
_proto(_g, "GdipTranslateWorldTransform", ctypes.c_int, VP, ctypes.c_float, ctypes.c_float, ctypes.c_int)
_proto(_g, "GdipCreateFontFamilyFromName", ctypes.c_int, wt.LPCWSTR, VP, ctypes.POINTER(VP))
_proto(_g, "GdipDeleteFontFamily", ctypes.c_int, VP)
_proto(_g, "GdipCreateFont", ctypes.c_int, VP, ctypes.c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipDeleteFont", ctypes.c_int, VP)
_proto(_g, "GdipCreateStringFormat", ctypes.c_int, ctypes.c_int, ctypes.c_ushort, ctypes.POINTER(VP))
_proto(_g, "GdipDeleteStringFormat", ctypes.c_int, VP)
_proto(_g, "GdipSetStringFormatAlign", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetStringFormatLineAlign", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetStringFormatTrimming", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipSetStringFormatFlags", ctypes.c_int, VP, ctypes.c_int)
_proto(_g, "GdipDrawString", ctypes.c_int, VP, wt.LPCWSTR, ctypes.c_int, VP, ctypes.POINTER(RectF), VP, VP)
_proto(_g, "GdipMeasureString", ctypes.c_int, VP, wt.LPCWSTR, ctypes.c_int, VP, ctypes.POINTER(RectF), VP,
       ctypes.POINTER(RectF), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
_proto(_g, "GdipDrawImageRectRect", ctypes.c_int, VP, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
       ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_int, VP, VP, VP)
_proto(_g, "GdipDrawImageRect", ctypes.c_int, VP, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipCreateImageAttributes", ctypes.c_int, ctypes.POINTER(VP))
_proto(_g, "GdipDisposeImageAttributes", ctypes.c_int, VP)
_proto(_g, "GdipSetImageAttributesColorMatrix", ctypes.c_int, VP, ctypes.c_int, ctypes.POINTER(ColorMatrix), VP, ctypes.c_int)
_proto(_g, "GdipSetImageAttributesWrapMode", ctypes.c_int, VP, ctypes.c_int, ctypes.c_uint, ctypes.c_int)
_proto(_g, "GdipDeleteBrush", ctypes.c_int, VP)
_proto(_g, "GdipDeletePen", ctypes.c_int, VP)
_proto(_g, "GdipDeletePath", ctypes.c_int, VP)
_proto(_g, "GdipCreatePathGradientFromPath", ctypes.c_int, VP, ctypes.POINTER(VP))
_proto(_g, "GdipSetPathGradientCenterColor", ctypes.c_int, VP, ctypes.c_uint)
_proto(_g, "GdipSetPathGradientCenterPoint", ctypes.c_int, VP, ctypes.POINTER(PointF))
_proto(_g, "GdipSetPathGradientSurroundColorsWithCount", ctypes.c_int, VP, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_int))
_proto(_g, "GdipCreateHatchBrush", ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(VP))

class GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

CLSID_PNG = GUID(0x557cf406, 0x1a04, 0x11d3, (ctypes.c_ubyte * 8)(0x9a, 0x73, 0x00, 0x00, 0xf8, 0x1e, 0xf3, 0x2e))
_proto(_g, "GdipSaveImageToFile", ctypes.c_int, VP, wt.LPCWSTR, ctypes.c_void_p, VP)

PIXEL_ARGB = 0x26200A
PIXEL_PARGB = 0xE200B
PIXEL_RGB = 0x22009
UNIT_PIXEL = 2


def argb(a, r, g, b):
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def rgb(hexstr, a=255):
    h = hexstr.lstrip("#")
    return argb(a, int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def with_alpha(color, a):
    return (color & 0x00FFFFFF) | ((a & 0xFF) << 24)


def hex_to_rgb(hexstr):
    h = hexstr.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def lerp_rgb(c1, c2, t):
    r1, g1, b1 = hex_to_rgb(c1) if isinstance(c1, str) else c1
    r2, g2, b2 = hex_to_rgb(c2) if isinstance(c2, str) else c2
    return (int(round(r1 + (r2 - r1) * t)), int(round(g1 + (g2 - g1) * t)), int(round(b1 + (b2 - b1) * t)))


def rgb_a(t, a=255):
    return argb(a, t[0], t[1], t[2])

# ================================================================ GDI+ helpers

_GP_TOKEN = None


def gdiplus_start():
    global _GP_TOKEN
    if _GP_TOKEN is None:
        token = ctypes.c_size_t()
        si = GdiplusStartupInput(1, None, 0, 0)
        rc = _g.GdiplusStartup(ctypes.byref(token), ctypes.byref(si), None)
        if rc != 0:
            raise OSError("GdiplusStartup failed (%d)" % rc)
        _GP_TOKEN = token
    return _GP_TOKEN


class Canvas:
    """A 32-bit bitmap. The visible frame is drawn straight into its top-down DIB."""

    def __init__(self, w, h, fmt=PIXEL_PARGB, screen=False):
        self.w, self.h = int(w), int(h)
        self.fmt = fmt
        self.dib = None
        size = max(1, self.w * self.h * 4)
        if screen:
            self.dib = make_dib(self.w, self.h)
            if not self.dib[0] or not self.dib[3]:
                free_dib(*self.dib[:3])
                raise OSError("无法创建桌面绘图缓冲区")
            self.buf = (ctypes.c_char * size).from_address(self.dib[3])
        else:
            self.buf = ctypes.create_string_buffer(size)
        self.bmp = VP()
        rc = _g.GdipCreateBitmapFromScan0(self.w, self.h, self.w * 4, fmt, self.buf, ctypes.byref(self.bmp))
        if rc != 0:
            if self.dib:
                free_dib(*self.dib[:3])
            raise OSError("GdipCreateBitmapFromScan0 failed (%d)" % rc)
        self._g = None

    def graphics(self):
        if self._g is None:
            self._g = VP()
            _g.GdipGetImageGraphicsContext(self.bmp, ctypes.byref(self._g))
        return self._g

    def dispose(self):
        if self._g is not None:
            _g.GdipDeleteGraphics(self._g)
            self._g = None
        if self.bmp:
            _g.GdipDisposeImage(self.bmp)
            self.bmp = None
        self.buf = None
        if self.dib:
            free_dib(*self.dib[:3])
            self.dib = None


def make_rounded_path(x, y, w, h, r):
    """Rounded-rect path (physical px). r is clamped."""
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    path = VP()
    _g.GdipCreatePath(1, ctypes.byref(path))
    x0, y0, x1, y1 = x, y, x + w, y + h
    _g.GdipAddPathLine(path, x0 + r, y0, x1 - r, y0)
    _g.GdipAddPathArc(path, x1 - 2 * r, y0, 2 * r, 2 * r, -90.0, 90.0)
    _g.GdipAddPathLine(path, x1, y0 + r, x1, y1 - r)
    _g.GdipAddPathArc(path, x1 - 2 * r, y1 - 2 * r, 2 * r, 2 * r, 0.0, 90.0)
    _g.GdipAddPathLine(path, x1 - r, y1, x0 + r, y1)
    _g.GdipAddPathArc(path, x0, y1 - 2 * r, 2 * r, 2 * r, 90.0, 90.0)
    _g.GdipAddPathLine(path, x0, y1 - r, x0, y0 + r)
    _g.GdipAddPathArc(path, x0, y0, 2 * r, 2 * r, 180.0, 90.0)
    _g.GdipClosePathFigure(path)
    return path


def make_ellipse_path(x, y, w, h):
    path = VP()
    _g.GdipCreatePath(0, ctypes.byref(path))
    _g.GdipAddPathEllipse(path, x, y, w, h)
    _g.GdipClosePathFigure(path)
    return path


class Painter:
    """Drawing helper: all coordinates are logical px, scaled by `s` internally."""

    def __init__(self, g, s, shared=None):
        self.g = g
        self.s = float(s)
        self._owns = shared is None
        self._shared = shared
        if shared is None:
            self._fams = {}
            self._fonts = {}
            self._fmts = {}
        else:
            # families/fonts are process-global in GDI+ and independent of the graphics context;
            # share them so a temporary painter never deletes fonts the main frame still uses
            # (deleting a font family flushed GDI+'s glyph cache and made the next text draw
            # stall for 10-18 ms on resize frames)
            self._fams, self._fonts, self._fmts = shared

    # -------- resources
    def _family(self, name):
        fam = self._fams.get(name)
        if fam is None:
            fam = VP()
            rc = _g.GdipCreateFontFamilyFromName(name, None, ctypes.byref(fam))
            if rc != 0:
                fam = None
            self._fams[name] = fam if fam else False
        return fam or None

    def font(self, family, px, bold=False):
        px = round(px * 4) / 4 if family == FONT_ICON else px
        key = (family, px, bold)
        f = self._fonts.get(key)
        if f is None:
            fam = self._family(family)
            if fam is None:
                fam = self._family(FONT_UI)
            f = VP()
            rc = _g.GdipCreateFont(fam, float(px * self.s), 1 if bold else 0, UNIT_PIXEL, ctypes.byref(f))
            if rc != 0:
                return None
            self._fonts[key] = f
        return f

    def fmt(self, align=0, linealign=1, trimming=0, flags=0x1000):
        key = (align, linealign, trimming, flags)
        f = self._fmts.get(key)
        if f is None:
            f = VP()
            _g.GdipCreateStringFormat(flags, 0, ctypes.byref(f))
            _g.GdipSetStringFormatAlign(f, align)
            _g.GdipSetStringFormatLineAlign(f, linealign)
            if trimming:
                _g.GdipSetStringFormatTrimming(f, trimming)
            self._fmts[key] = f
        return f

    # -------- primitive brushes / pens
    def _solid(self, color):
        b = VP()
        _g.GdipCreateSolidFill(color, ctypes.byref(b))
        return b

    def _linegrad(self, x, y, w, h, c1, c2, angle=90.0, stops=None):
        rf = RectF(x * self.s, y * self.s, w * self.s, h * self.s)
        b = VP()
        _g.GdipCreateLineBrushFromRectWithAngle(ctypes.byref(rf), c1, c2, float(angle), 1, 0, ctypes.byref(b))
        if stops:
            colors = (ctypes.c_uint * len(stops))(*[c for _, c in stops])
            positions = (ctypes.c_float * len(stops))(*[p for p, _ in stops])
            _g.GdipSetLinePresetBlend(b, colors, positions, len(stops))
        return b

    def _radial(self, x, y, w, h, center_color, edge_color, cx=0.5, cy=0.5):
        path = make_ellipse_path(x * self.s, y * self.s, w * self.s, h * self.s)
        b = VP()
        _g.GdipCreatePathGradientFromPath(path, ctypes.byref(b))
        _g.GdipSetPathGradientCenterColor(b, center_color)
        _g.GdipSetPathGradientCenterPoint(b, ctypes.byref(PointF((x + w * cx) * self.s, (y + h * cy) * self.s)))
        cols = (ctypes.c_uint * 1)(edge_color)
        cnt = ctypes.c_int(1)
        _g.GdipSetPathGradientSurroundColorsWithCount(b, cols, ctypes.byref(cnt))
        _g.GdipDeletePath(path)
        return b

    # -------- paths
    def rr_path(self, x, y, w, h, r):
        s = self.s
        return make_rounded_path(x * s, y * s, w * s, h * s, r * s)

    # -------- fills / strokes
    def fill_path(self, path, color=None, brush=None, delete_brush=True):
        own = brush is None
        if own:
            brush = self._solid(color)
        _g.GdipFillPath(self.g, brush, path)
        if own or delete_brush:
            _g.GdipDeleteBrush(brush)

    def stroke_path(self, path, color=None, brush=None, width=1.0, delete_brush=True):
        own = brush is None
        if own:
            brush = self._solid(color)
        pen = VP()
        _g.GdipCreatePen2(brush, float(width * self.s), UNIT_PIXEL, ctypes.byref(pen))
        _g.GdipSetPenLineJoin(pen, 2)
        _g.GdipDrawPath(self.g, pen, path)
        _g.GdipDeletePen(pen)
        if own or delete_brush:
            _g.GdipDeleteBrush(brush)

    def fill_round(self, x, y, w, h, r, color=None, brush=None, delete_brush=True):
        path = self.rr_path(x, y, w, h, r)
        self.fill_path(path, color=color, brush=brush, delete_brush=delete_brush)
        _g.GdipDeletePath(path)

    def stroke_round(self, x, y, w, h, r, color=None, brush=None, width=1.0, delete_brush=True):
        path = self.rr_path(x, y, w, h, r)
        self.stroke_path(path, color=color, brush=brush, width=width, delete_brush=delete_brush)
        _g.GdipDeletePath(path)

    def fill_round_grad(self, x, y, w, h, r, c1, c2, angle=90.0, stops=None):
        path = self.rr_path(x, y, w, h, r)
        brush = self._linegrad(x, y, w, h, c1, c2, angle, stops)
        _g.GdipFillPath(self.g, brush, path)
        _g.GdipDeleteBrush(brush)
        _g.GdipDeletePath(path)

    def stroke_round_grad(self, x, y, w, h, r, c1, c2, angle=90.0, width=1.0, stops=None):
        path = self.rr_path(x, y, w, h, r)
        brush = self._linegrad(x, y, w, h, c1, c2, angle, stops)
        pen = VP()
        _g.GdipCreatePen2(brush, float(width * self.s), UNIT_PIXEL, ctypes.byref(pen))
        _g.GdipSetPenLineJoin(pen, 2)
        _g.GdipDrawPath(self.g, pen, path)
        _g.GdipDeletePen(pen)
        _g.GdipDeleteBrush(brush)
        _g.GdipDeletePath(path)

    def fill_ellipse(self, x, y, w, h, color=None, brush=None, delete_brush=True):
        own = brush is None
        if own:
            brush = self._solid(color)
        _g.GdipFillEllipse(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        if own or delete_brush:
            _g.GdipDeleteBrush(brush)

    def fill_rect(self, x, y, w, h, color=None, brush=None, delete_brush=True):
        own = brush is None
        if own:
            brush = self._solid(color)
        _g.GdipFillRectangle(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        if own or delete_brush:
            _g.GdipDeleteBrush(brush)

    def fill_rect_grad(self, x, y, w, h, c1, c2, angle=90.0, stops=None):
        brush = self._linegrad(x, y, w, h, c1, c2, angle, stops)
        _g.GdipFillRectangle(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        _g.GdipDeleteBrush(brush)

    def glow(self, x, y, w, h, center_color, edge_color=0):
        brush = self._radial(x, y, w, h, center_color, edge_color)
        _g.GdipFillEllipse(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        _g.GdipDeleteBrush(brush)

    # -------- clipping / state
    def save(self):
        st = ctypes.c_size_t()
        _g.GdipSaveGraphics(self.g, ctypes.byref(st))
        return st

    def restore(self, st):
        _g.GdipRestoreGraphics(self.g, st)

    def reset_clip(self):
        _g.GdipResetClip(self.g)

    def clip_round(self, x, y, w, h, r, combine=1):
        path = self.rr_path(x, y, w, h, r)
        _g.GdipSetClipPath(self.g, path, combine)
        _g.GdipDeletePath(path)

    def clip_rect(self, x, y, w, h, combine=1):
        s = self.s
        _g.GdipSetClipRect(self.g, x * s, y * s, w * s, h * s, combine)

    def translate(self, dx, dy):
        _g.GdipTranslateWorldTransform(self.g, dx * self.s, dy * self.s, 0)

    # -------- text
    def text(self, text, x, y, w, h, family, px, color, bold=False, align=0, linealign=1,
             trimming=0, flags=0x1000, shadow=None, measure=False):
        font = self.font(family, px, bold)
        if font is None:
            return None
        fmt = self.fmt(align, linealign, trimming, flags)
        sc = self.s
        rect = RectF(x * sc, y * sc, w * sc, h * sc)
        if measure:
            box = RectF()
            _g.GdipMeasureString(self.g, text, -1, font, ctypes.byref(rect), fmt, ctypes.byref(box), None, None)
            return box.Width / sc, box.Height / sc
        if shadow and shadow[2] >> 24:
            sdx, sdy, scol = shadow
            brush = self._solid(scol)
            srect = RectF((x + sdx) * sc, (y + sdy) * sc, w * sc, h * sc)
            _g.GdipDrawString(self.g, text, -1, font, ctypes.byref(srect), fmt, brush)
            _g.GdipDeleteBrush(brush)
        brush = self._solid(color)
        _g.GdipDrawString(self.g, text, -1, font, ctypes.byref(rect), fmt, brush)
        _g.GdipDeleteBrush(brush)
        return None

    def draw_image(self, bmp, x, y, w, h, src=None):
        s = self.s
        if src is None:
            _g.GdipDrawImageRectRect(self.g, bmp, x * s, y * s, w * s, h * s, 0, 0, w * s, h * s, UNIT_PIXEL, None, None, None)
        else:
            sx, sy, sw, sh = src
            _g.GdipDrawImageRectRect(self.g, bmp, x * s, y * s, w * s, h * s, sx, sy, sw, sh, UNIT_PIXEL, None, None, None)

    def draw_canvas_at(self, canvas, x, y):
        """Draw a full-resolution canvas at a physical pixel offset (no scaling, may be negative)."""
        _g.GdipDrawImageRectRect(self.g, canvas.bmp, x, y, canvas.w, canvas.h, 0, 0, canvas.w, canvas.h, UNIT_PIXEL, None, None, None)

    def draw_canvas_1to1(self, canvas, x=0, y=0):
        """Draw a full-resolution canvas at a physical pixel offset (no scaling)."""
        _g.GdipDrawImageRectRect(self.g, canvas.bmp, x, y, canvas.w, canvas.h, 0, 0, canvas.w, canvas.h, UNIT_PIXEL, None, None, None)

    def draw_canvas_scaled(self, canvas, x, y, w, h, attrs=None):
        _g.GdipDrawImageRectRect(self.g, canvas.bmp, x, y, w, h, 0, 0, canvas.w, canvas.h, UNIT_PIXEL, attrs, None, None)

    def draw_canvas_stretch(self, canvas, w_px, h_px):
        """Stretch a canvas over the whole target bitmap (physical px, no world transform)."""
        _g.GdipDrawImageRectRect(self.g, canvas.bmp, 0, 0, w_px, h_px, 0, 0, canvas.w, canvas.h, UNIT_PIXEL, None, None, None)

    def set_graphics_quality(self):
        _g.GdipSetSmoothingMode(self.g, 4)
        _g.GdipSetPixelOffsetMode(self.g, 2)
        _g.GdipSetTextRenderingHint(self.g, 4)
        _g.GdipSetInterpolationMode(self.g, 7)
        # HighQuality (2) compositing is software gamma-correct blending: ~8x slower per frame.
        _g.GdipSetCompositingQuality(self.g, 1)

    def dispose(self):
        if not self._owns:
            return
        for f in self._fonts.values():
            _g.GdipDeleteFont(f)
        for f in self._fmts.values():
            _g.GdipDeleteStringFormat(f)
        for fam in self._fams.values():
            if fam:
                _g.GdipDeleteFontFamily(fam)
        self._fonts.clear()
        self._fmts.clear()
        self._fams.clear()


def wrap_attrs():
    """ImageAttributes with TileFlipXY edge wrapping so an upscale fills its border pixels with
    the nearest source edge instead of fading them toward transparent."""
    attrs = VP()
    _g.GdipCreateImageAttributes(ctypes.byref(attrs))
    _g.GdipSetImageAttributesWrapMode(attrs, 3, 0, 0)
    return attrs


def saturate_small(canvas, sat=1.55):
    """Boost saturation of a small opaque BGRA canvas in place (luma-preserving).

    Only the small blurred map needs a saturation adjustment.

    The input channels are copied before writing back.  A memoryview slice such as
    ``mv[2::4]`` is a live view, so overwriting R before deriving G/B would feed the
    already-saturated R back into their calculations and shift the hue towards pink.
    """
    if abs(sat - 1.0) < 1e-3:
        return
    mv = memoryview(canvas.buf).cast("B")
    # Snapshot the three source planes: all output channels must use the original
    # R/G/B values, not values already rewritten in the buffer.
    r = bytes(mv[2::4])
    g = bytes(mv[1::4])
    b = bytes(mv[0::4])
    t = 1.0 - sat
    lr, lg, lb = 0.2126 * t, 0.7152 * t, 0.0722 * t
    mv[2::4] = bytes(max(0, min(255, int(0.5 + (lr + sat) * x + lg * y + lb * z))) for x, y, z in zip(r, g, b))
    mv[1::4] = bytes(max(0, min(255, int(0.5 + lr * x + (lg + sat) * y + lb * z))) for x, y, z in zip(r, g, b))
    mv[0::4] = bytes(max(0, min(255, int(0.5 + lr * x + lg * y + (lb + sat) * z))) for x, y, z in zip(r, g, b))
    mv[3::4] = b"\xff" * (canvas.w * canvas.h)


def _gdiplus_scale(dst_canvas, src_canvas, dw, dh, interp, attrs=None):
    """Resample src into dst canvas with GDI+ (interpolated, no gamma stall)."""
    g = dst_canvas.graphics()
    _g.GdipSetInterpolationMode(g, interp)
    _g.GdipSetPixelOffsetMode(g, 2)
    _g.GdipSetCompositingQuality(g, 1)
    _g.GdipGraphicsClear(g, 0)
    _g.GdipDrawImageRectRect(g, src_canvas.bmp, 0, 0, dw, dh, 0, 0, src_canvas.w, src_canvas.h,
                             UNIT_PIXEL, attrs, None, None)


def blur_soft(src_canvas, w, h, sat=1.55, div1=6, div2=5, previous=None):
    """Backdrop blur like a frosted panel: two interpolated HighQualityBicubic downscales (each
    pass averages the pixels it skips), a tint-preserving saturation adjustment on the tiny
    result, then one HighQualityBilinear upscale back to full size.

    Returns (opaque PARGB Canvas w x h, signature bytes of the small image). The signature is
    taken before saturation and is opaque, so unchanged desktop content is recognised cheaply.
    """
    if w < 8 or h < 8 or w != src_canvas.w or h != src_canvas.h:
        return None, None
    cur, cw, ch = src_canvas, src_canvas.w, src_canvas.h
    owned = []
    attrs = wrap_attrs()
    try:
        for div in (div1, div2):
            if div <= 1:
                continue
            nw, nh = max(2, cw // div), max(2, ch // div)
            nxt = Canvas(nw, nh)
            owned.append(nxt)
            _gdiplus_scale(nxt, cur, nw, nh, 7, attrs)
            cur, cw, ch = nxt, nw, nh
        sig = bytes(memoryview(cur.buf).cast("B"))
        if sig == previous:
            return None, sig
        saturate_small(cur, sat)
        out = Canvas(w, h)
        _gdiplus_scale(out, cur, w, h, 6, attrs)
        mv = memoryview(out.buf).cast("B")
        mv[3::4] = b"\xff" * (w * h)      # opaque backdrop
        return out, sig
    finally:
        _g.GdipDisposeImageAttributes(attrs)
        for c in owned:
            c.dispose()


def blur_canvas(src_canvas, w, h, div1=6, div2=5, sat=1.55):
    """Return a new Canvas (w x h PARGB) holding a blurred + saturated copy of src."""
    out, _sig = blur_soft(src_canvas, w, h, sat=sat, div1=div1, div2=div2)
    return out


def save_png(canvas, path):
    rc = _g.GdipSaveImageToFile(canvas.bmp, path, ctypes.byref(CLSID_PNG), None)
    return rc

# ================================================================ Liquid glass rendering (squircles)

_proto(_g, "GdipAddPathBezier", ctypes.c_int, VP,
       ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
       ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)
_proto(_g, "GdipDrawLine", ctypes.c_int, VP, VP, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float)

SQUIRCLE_K = 1.528
SQUIRCLE_C = 0.178  # control point distance as fraction of corner span


def make_smooth_rr(x, y, w, h, r):
    """Continuous-curvature (squircle-like) rounded rectangle path, physical px."""
    r = max(0.0, float(r))
    a = min(SQUIRCLE_K * r, w / 2.0, h / 2.0)
    c = a * SQUIRCLE_C
    x0, y0, x1, y1 = x, y, x + w, y + h
    path = VP()
    _g.GdipCreatePath(1, ctypes.byref(path))
    if a < 0.5:
        _g.GdipAddPathLine(path, x0, y0, x1, y0)
        _g.GdipAddPathLine(path, x1, y0, x1, y1)
        _g.GdipAddPathLine(path, x1, y1, x0, y1)
        _g.GdipAddPathLine(path, x0, y1, x0, y0)
        _g.GdipClosePathFigure(path)
        return path
    # top edge -> TR corner -> right edge -> BR -> bottom -> BL -> left -> TL
    _g.GdipAddPathLine(path, x0 + a, y0, x1 - a, y0)
    _g.GdipAddPathBezier(path, x1 - a, y0, x1 - c, y0, x1, y0 + c, x1, y0 + a)
    _g.GdipAddPathLine(path, x1, y0 + a, x1, y1 - a)
    _g.GdipAddPathBezier(path, x1, y1 - a, x1, y1 - c, x1 - c, y1, x1 - a, y1)
    _g.GdipAddPathLine(path, x1 - a, y1, x0 + a, y1)
    _g.GdipAddPathBezier(path, x0 + a, y1, x0 + c, y1, x0, y1 - c, x0, y1 - a)
    _g.GdipAddPathLine(path, x0, y1 - a, x0, y0 + a)
    _g.GdipAddPathBezier(path, x0, y0 + a, x0, y0 + c, x0 + c, y0, x0 + a, y0)
    _g.GdipClosePathFigure(path)
    return path


def make_smooth_ellipse(x, y, w, h):
    path = VP()
    _g.GdipCreatePath(0, ctypes.byref(path))
    _g.GdipAddPathEllipse(path, x, y, w, h)
    _g.GdipClosePathFigure(path)
    return path


class GlassPainter(Painter):
    """Painter with squircle shapes for the liquid-glass look."""

    def sr(self, x, y, w, h, r):
        s = self.s
        return make_smooth_rr(x * s, y * s, w * s, h * s, r * s)

    def fill_sr(self, x, y, w, h, r, color=None, brush=None, delete_brush=True):
        path = self.sr(x, y, w, h, r)
        self.fill_path(path, color=color, brush=brush, delete_brush=delete_brush)
        _g.GdipDeletePath(path)

    def stroke_sr(self, x, y, w, h, r, color=None, brush=None, width=1.0, delete_brush=True):
        path = self.sr(x, y, w, h, r)
        self.stroke_path(path, color=color, brush=brush, width=width, delete_brush=delete_brush)
        _g.GdipDeletePath(path)

    def clip_sr(self, x, y, w, h, r, combine=1):
        path = self.sr(x, y, w, h, r)
        _g.GdipSetClipPath(self.g, path, combine)
        _g.GdipDeletePath(path)

    def line(self, x1, y1, x2, y2, color, width=1.0):
        b = self._solid(color)
        pen = VP()
        _g.GdipCreatePen2(b, float(width * self.s), UNIT_PIXEL, ctypes.byref(pen))
        _g.GdipSetPenStartCap(pen, 2)  # round
        _g.GdipSetPenEndCap(pen, 2)
        _g.GdipSetPenLineJoin(pen, 2)
        _g.GdipDrawLine(self.g, pen, x1 * self.s, y1 * self.s, x2 * self.s, y2 * self.s)
        _g.GdipDeletePen(pen)
        _g.GdipDeleteBrush(b)

    def gradient_rect(self, x, y, w, h, stops, angle=90.0):
        """stops: [(pos0..1, argb), ...] over the given rect."""
        brush = self._linegrad(x, y, w, h, stops[0][1], stops[-1][1], angle, stops)
        _g.GdipFillRectangle(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        _g.GdipDeleteBrush(brush)

    def gradient_sr(self, x, y, w, h, r, stops, angle=90.0):
        path = self.sr(x, y, w, h, r)
        brush = self._linegrad(x, y, w, h, stops[0][1], stops[-1][1], angle, stops)
        _g.GdipFillPath(self.g, brush, path)
        _g.GdipDeleteBrush(brush)
        _g.GdipDeletePath(path)

    def radial(self, x, y, w, h, center_color, edge_color=0):
        brush = self._radial(x, y, w, h, center_color, edge_color)
        _g.GdipFillEllipse(self.g, brush, x * self.s, y * self.s, w * self.s, h * self.s)
        _g.GdipDeleteBrush(brush)


def ease_out(t):
    t = clamp(t, 0.0, 1.0)
    return 1.0 - (1.0 - t) ** 3


def ease_in_out(t):
    t = clamp(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


# ---- spring physics (iOS-like motion with a touch of overshoot) -----------

def spring_params(response, damping):
    """(response seconds, damping ratio) -> stiffness and damping coefficients."""
    w = 2.0 * math.pi / max(0.02, response)
    return w * w, 2.0 * damping * w


def spring_integrate(x, v, target, k, c, dt):
    """Advance a damped spring by dt; fixed sub-steps keep it stable at any frame rate."""
    n = max(1, int(math.ceil(dt / 0.004)))
    h = dt / n
    for _ in range(n):
        v += (-k * (x - target) - c * v) * h
        x += v * h
    return x, v


def spring_settled(x, target, v, eps=0.0015, veps=0.02):
    return abs(x - target) < eps and abs(v) < veps


SPR_EXPAND = spring_params(0.46, 0.62)    # list opens: brisk, lands with a visible bounce (~8%)
SPR_COLLAPSE = spring_params(0.30, 0.95)  # list closes: fast, no overshoot
SPR_FILE = spring_params(0.38, 0.64)      # per-file staggered entrance
SPR_PRESS = spring_params(0.24, 0.60)     # press squish
SPR_SCROLL = spring_params(0.34, 0.80)    # wheel / auto-scroll glide
SPR_LIFT = spring_params(0.26, 0.82)      # drag: shadow lifts
SPR_NAV = spring_params(0.32, 0.76)
NAV_POS = {"all": 0.0, "favorites": 1.0, "recent": 2.0}
FILE_STAGGER = 0.032                      # seconds between file rows


class Layout:
    """Geometry of the widget content for the current animation progress."""

    def __init__(self, groups, progress, s, max_card_h):
        self.s = s
        self.items = []
        self.rows_view_h = F_MIN_ROWS_H
        self.card_h = F_HEADER_H + F_MIN_ROWS_H + F_FOOTER_H
        self.empty = True
        self.content_h = 0.0
        y = 0.0
        for key, badge, c1, c2, _exts in CATS:
            files = groups.get(key) or []
            if not files:
                continue
            self.empty = False
            item = {"key": key, "badge": badge, "c1": c1, "c2": c2, "y": y, "h": F_ROW_H, "files": [],
                    "count": len(files), "list_y": None, "list_h": 0.0, "vis_h": 0.0, "p": 0.0}
            y += F_ROW_H
            p = clamp(progress.get(key, 0.0), 0.0, 1.25)
            if p > 0.0005:
                list_h = F_LIST_PAD * 2 + len(files) * F_FILE_H
                # Bound the bounce in pixels even for thousands of files.
                vis = min(list_h * p, list_h + 18.0)
                item["p"] = p
                item["list_y"] = y + F_LIST_GAP
                item["list_h"] = list_h
                item["vis_h"] = vis
                item["files"] = files
                y += F_LIST_GAP + vis
            y += F_ROW_GAP
            self.items.append(item)
        self.content_h = max(0.0, y - F_ROW_GAP) if not self.empty else 110.0
        cap = max(F_MIN_ROWS_H, max_card_h - F_HEADER_H - F_FOOTER_H)
        self.rows_view_h = min(self.content_h, cap)
        self.card_h = F_HEADER_H + self.rows_view_h + F_FOOTER_H

    def item(self, key):
        for it in self.items:
            if it["key"] == key:
                return it
        return None

    def max_scroll(self):
        return max(0.0, self.content_h - self.rows_view_h)


# ================================================================ palette / theme

WHITE = argb(255, 255, 255, 255)
C_TEXT = argb(248, 255, 255, 255)
C_TEXT_SOFT = argb(180, 232, 240, 255)
C_TEXT_DIM = argb(116, 224, 234, 255)
C_ACCENT = argb(255, 130, 226, 255)

THEME_DARK = {
    "shadow_a": 132, "shadow_b": 84,
    "text": C_TEXT, "text_soft": C_TEXT_SOFT, "text_dim": C_TEXT_DIM,
    "text_shadow": argb(64, 0, 0, 0),
    "veil_top": argb(128, 15, 19, 28), "veil_mid": argb(115, 12, 16, 24), "veil_bot": argb(134, 9, 14, 21),
    "sheen_top": argb(38, 255, 255, 255), "sheen_mid": argb(14, 255, 255, 255),
    "glow1": argb(26, 246, 250, 255), "glow2": argb(16, 242, 247, 255),
    "shade_bot": argb(56, 0, 4, 14),
    "rim": [(0.0, argb(215, 255, 255, 255)), (0.22, argb(112, 255, 255, 255)),
            (0.5, argb(34, 255, 255, 255)), (0.8, argb(58, 255, 255, 255)),
            (1.0, argb(150, 255, 255, 255))],
    "inner_rim": argb(26, 255, 255, 255),
    "outer_line": 0,
    "pill_c": WHITE, "pill_top": 30, "pill_bot": 14,
    "pill_hover_add": 30, "pill_hover_bot_add": 22,
    "pill_exp_add": 34, "pill_exp_bot_add": 30,
    "pill_stroke_top": argb(92, 255, 255, 255), "pill_stroke_bot": argb(22, 255, 255, 255),
    "chevron": argb(226, 236, 244, 255), "chevron_dim": argb(140, 228, 238, 255),
    "list_top": argb(46, 8, 12, 26), "list_bot": argb(30, 8, 12, 26),
    "list_stroke": argb(34, 255, 255, 255), "list_shadow": argb(44, 0, 0, 0),
    "file_hover_c": WHITE, "file_hover_a": 44,
    "meta_a": 150,
    "reveal_bg_c": WHITE, "reveal_bg_a": 22,
    "reveal_icon": argb(140, 232, 240, 255), "reveal_icon_hot": argb(245, 255, 255, 255),
    "btn_bg": argb(30, 255, 255, 255), "btn_bg_hover": argb(64, 255, 255, 255),
    "btn_stroke": argb(40, 255, 255, 255),
    "btn_icon": argb(210, 232, 240, 255), "btn_icon_hover": WHITE,
    "pin_bg": argb(92, 104, 190, 255), "pin_bg_hover": argb(120, 120, 204, 255),
    "pin_icon": argb(255, 178, 240, 255),
    "sep_c": WHITE, "sep_a": 26,
    "footer": argb(112, 224, 234, 255),
    "scrollbar": argb(84, 255, 255, 255),
    "base_fill": argb(255, 26, 32, 42),
    "glint_a": 34, "sweep_a": 26,
}

THEME_LIGHT = {
    "shadow_a": 120, "shadow_b": 76,
    "text": argb(240, 16, 24, 40), "text_soft": argb(168, 20, 30, 48), "text_dim": argb(116, 20, 30, 48),
    "text_shadow": 0,
    "veil_top": argb(158, 255, 255, 255), "veil_mid": argb(112, 250, 252, 255), "veil_bot": argb(150, 246, 250, 255),
    "sheen_top": argb(104, 255, 255, 255), "sheen_mid": argb(30, 255, 255, 255),
    "glow1": argb(70, 255, 255, 255), "glow2": argb(24, 247, 250, 255),
    "shade_bot": argb(20, 40, 60, 110),
    "rim": [(0.0, argb(255, 255, 255, 255)), (0.3, argb(160, 255, 255, 255)),
            (0.55, argb(88, 255, 255, 255)), (0.8, argb(124, 255, 255, 255)),
            (1.0, argb(226, 255, 255, 255))],
    "inner_rim": argb(16, 20, 30, 60),
    "outer_line": argb(44, 0, 10, 30),
    "pill_c": WHITE, "pill_top": 104, "pill_bot": 68,
    "pill_hover_add": 40, "pill_hover_bot_add": 30,
    "pill_exp_add": 42, "pill_exp_bot_add": 36,
    "pill_stroke_top": argb(205, 255, 255, 255), "pill_stroke_bot": argb(118, 255, 255, 255),
    "chevron": argb(220, 16, 24, 40), "chevron_dim": argb(150, 16, 24, 40),
    "list_top": argb(116, 255, 255, 255), "list_bot": argb(78, 255, 255, 255),
    "list_stroke": argb(150, 255, 255, 255), "list_shadow": argb(26, 30, 50, 90),
    "file_hover_c": WHITE, "file_hover_a": 110,
    "meta_a": 140,
    "reveal_bg_c": WHITE, "reveal_bg_a": 96,
    "reveal_icon": argb(150, 20, 30, 48), "reveal_icon_hot": argb(240, 16, 24, 40),
    "btn_bg": argb(112, 255, 255, 255), "btn_bg_hover": argb(190, 255, 255, 255),
    "btn_stroke": argb(160, 255, 255, 255),
    "btn_icon": argb(150, 24, 34, 52), "btn_icon_hover": argb(236, 16, 24, 40),
    "pin_bg": argb(236, 56, 138, 250), "pin_bg_hover": argb(240, 84, 156, 255),
    "pin_icon": WHITE,
    "sep_c": argb(255, 20, 30, 50), "sep_a": 40,
    "footer": argb(112, 20, 30, 48),
    "scrollbar": argb(86, 16, 24, 40),
    "base_fill": argb(255, 233, 237, 242),
    "glint_a": 60, "sweep_a": 64,
}


def mixc(c1, c2, t):
    """Interpolate two ARGB colours."""
    t = clamp(t, 0.0, 1.0)
    a = int(round(((c1 >> 24) & 0xFF) + (((c2 >> 24) & 0xFF) - ((c1 >> 24) & 0xFF)) * t))
    r = int(round(((c1 >> 16) & 0xFF) + (((c2 >> 16) & 0xFF) - ((c1 >> 16) & 0xFF)) * t))
    g = int(round(((c1 >> 8) & 0xFF) + (((c2 >> 8) & 0xFF) - ((c1 >> 8) & 0xFF)) * t))
    b = int(round((c1 & 0xFF) + ((c2 & 0xFF) - (c1 & 0xFF)) * t))
    return argb(a, r, g, b)


def luminance_of(canvas, x0=0.14, x1=0.86, y0=0.08, y1=0.9):
    """Average perceived brightness (0..1) of the backdrop inside the card area."""
    w, h = canvas.w, canvas.h
    mv = memoryview(canvas.buf).cast('B')
    tot = 0.0
    n = 0
    for gy in range(14):
        y = int(h * (y0 + (y1 - y0) * (gy + 0.5) / 14.0))
        for gx in range(10):
            x = int(w * (x0 + (x1 - x0) * (gx + 0.5) / 10.0))
            i = (min(h - 1, max(0, y)) * w + min(w - 1, max(0, x))) * 4
            tot += 0.2126 * mv[i + 2] + 0.7152 * mv[i + 1] + 0.0722 * mv[i]
            n += 1
    return tot / (255.0 * max(1, n))


# ================================================================ View: state + painting (no window)

class View:
    """Render state of the glass card. Used by both the live widget and the offscreen preview."""

    def __init__(self, groups, s, width=CARD_W_DEFAULT, topmost=True):
        self.s = float(s)
        self.groups = groups
        self.sig = group_signature(groups)
        self.counts = None
        self.page = "all"
        self.nav_pos = self.nav_v = 0.0
        self.empty_message = None
        self.searching = False
        self.reduced = False
        self.expanded = None
        self.anim = {}
        self.scroll = 0.0
        self.scroll_target = 0.0
        self.scroll_v = 0.0
        self.dragging = False
        self.lift = 0.0
        self.lift_v = 0.0
        self.sweep_t = -1.0
        self.pointer = None
        self.pointer_a = 0.0
        self.pointer_target = 0.0
        self.hover = None
        self.pressed = None
        self.fade = {}
        self.press = {}           # name -> [x, v] press-squish spring
        self.file_in = {}         # (key, idx) -> [x, v, delay, k, c] staggered file entrance
        self.topmost = topmost
        self.max_card_h = float(F_MAX_CARD_H)
        self.backdrop = None
        self.backdrop_pos = (0, 0)
        self.backdrop_lum = 0.0
        self.force_theme = None
        self.theme = THEME_DARK
        self.layout = None
        self.screen = False
        self._out = None
        self._painter = None
        self._shadow = None
        # Composite cache invalidated on backdrop, geometry, lift or theme changes.
        self._static = None
        self._static_key = None
        self._edges = None
        self._edges_ready = False
        self._glint_sprites = {}
        self._glint_mask = None
        self._glow1_sprites = {}
        self._glow2_sprites = {}
        self.out_w = 0
        self.out_h = 0
        self._fonts = ({}, {}, {})
        self._trash = []          # canvases retired during a resize, disposed once the motion settles
        self.set_width(width)

    def set_width(self, width):
        if self._out:
            self.release_frames()
        self.card_w = float(width)
        self.W = self.card_w + 2 * F_PAD_X
        self.btn_rects = {}
        bx = F_PAD_X + self.card_w - 18.0 - (28.0 * 4 + 6.0 * 3)
        by = F_PAD_TOP + 22.0
        for i, name in enumerate(("search", "refresh", "pin", "close")):
            self.btn_rects[name] = (bx + i * 34.0, by, 28.0, 28.0)
        self._update_layout()

    # ------------------------------------------------------------ state helpers
    def progress(self):
        return {k: a["p"] for k, a in self.anim.items() if a["p"] > 0.00001}

    def _update_layout(self):
        self.layout = Layout(self.groups, self.progress(), self.s, self.max_card_h)

    def is_animating(self):
        for a in self.anim.values():
            if a["p"] != a["target"] or a["v"] != 0.0:
                return True
        if self.file_in:
            return True
        hov = self._fade_name(self.hover)
        for n in set(self.fade) | ({hov} if hov else set()):
            if self.fade.get(n, 0.0) != (1.0 if n == hov else 0.0):
                return True
        pr = self._fade_name(self.pressed)
        for n in set(self.press) | ({pr} if pr else set()):
            if self.press_val(n) != (1.0 if n == pr else 0.0):
                return True
        if abs(self.scroll - self.scroll_target) > 0.12 or abs(self.scroll_v) > 0.6:
            return True
        if self.nav_pos != NAV_POS.get(self.page, 0.0) or self.nav_v:
            return True
        if self.pointer_a != self.pointer_target:
            return True
        if self.lift != (1.0 if self.dragging else 0.0):
            return True
        return self.sweep_t >= 0.0

    # -- small accessors used by the painters
    def press_val(self, name):
        s = self.press.get(name)
        return s[0] if s else 0.0

    def view_scroll(self):
        """Scroll position as drawn: overshoot past the ends is rubber-banded."""
        ms = self.layout.max_scroll() if self.layout is not None else 0.0
        x = self.scroll
        if x < 0.0:
            return x * 0.35
        if x > ms:
            return ms + min((x - ms) * 0.35, 28.0)
        return x

    def trigger_sweep(self):
        self.sweep_t = 0.0

    def set_pointer(self, lx, ly):
        if self.reduced:
            return False
        lay = self.layout
        inside = (lay is not None and F_PAD_X <= lx <= F_PAD_X + self.card_w
                  and F_PAD_TOP <= ly <= F_PAD_TOP + lay.card_h)
        changed = False
        if inside:
            if self.pointer is None or abs(self.pointer[0] - lx) > 0.2 or abs(self.pointer[1] - ly) > 0.2:
                changed = True
            self.pointer = (lx, ly)
            if self.pointer_target != 1.0:
                self.pointer_target = 1.0
                changed = True
        elif self.pointer_target != 0.0:
            self.pointer_target = 0.0
            changed = True
        return changed

    def clear_pointer(self):
        if self.pointer_target != 0.0:
            self.pointer_target = 0.0
            return True
        return False

    # -- list expansion
    def _sync_targets(self):
        keys = set(self.anim) | ({self.expanded} if self.expanded else set())
        for k in keys:
            tgt = 1.0 if k == self.expanded else 0.0
            a = self.anim.get(k)
            if a is None:
                if tgt == 1.0:
                    self.anim[k] = {"p": 0.0, "v": 0.0, "target": 1.0, "k": SPR_EXPAND[0], "c": SPR_EXPAND[1]}
            elif a["target"] != tgt:
                a["target"] = tgt
                a["k"], a["c"] = SPR_EXPAND if tgt == 1.0 else SPR_COLLAPSE

    def _init_file_springs(self, key):
        files = self.groups.get(key) or []
        # Only the first viewport participates in the entrance cascade.
        for i in range(min(len(files), math.ceil(self.max_card_h / F_FILE_H) + 1)):
            if (key, i) in self.file_in:
                continue
            d = min(0.22, i * FILE_STAGGER)
            self.file_in[(key, i)] = [0.0, 0.0, d, SPR_FILE[0], SPR_FILE[1]]

    def _drop_file_springs(self, key):
        for k in [k for k in self.file_in if k[0] == key]:
            del self.file_in[k]

    def toggle(self, key):
        if self.expanded == key:
            self.expanded = None
            self._drop_file_springs(key)
        else:
            if self.expanded:
                self._drop_file_springs(self.expanded)
            self.expanded = key
            self._init_file_springs(key)
            lay = Layout(self.groups, {key: 1.0}, self.s, self.max_card_h)
            it = lay.item(key)
            if it is not None:
                ms = lay.max_scroll()
                bottom = it["y"] + it["h"] + F_LIST_GAP + it["list_h"]
                row_top = it["y"]
                if bottom > self.scroll_target + lay.rows_view_h:
                    # bring the tail of the list into view; never push its header row off the top
                    self.scroll_target = clamp(min(bottom - lay.rows_view_h, row_top), 0.0, ms)
                if row_top < self.scroll_target:
                    self.scroll_target = clamp(row_top, 0.0, ms)
        self.sweep_t = 0.0
        self._sync_targets()

    def set_groups(self, groups, sig=None):
        # Preserve in-flight springs only for unchanged rows. A refresh must
        # never replay the entrance of every file already on screen.
        for key, i in list(self.file_in):
            rows = groups.get(key, ())
            if i >= len(rows) or rows[i]["path"] != self.groups[key][i]["path"]:
                del self.file_in[key, i]
        self.groups = groups
        self.sig = sig if sig is not None else group_signature(groups)
        if self.expanded and not groups.get(self.expanded):
            self._drop_file_springs(self.expanded)
            self.expanded = None
        self._sync_targets()
        self.clamp_scroll()

    def _final_max_scroll(self):
        """Scroll range of the layout once every running animation has settled."""
        final = {k: a["target"] for k, a in self.anim.items()}
        if self.expanded:
            final[self.expanded] = 1.0
        return Layout(self.groups, final, self.s, self.max_card_h).max_scroll()

    def clamp_scroll(self):
        self._update_layout()
        ms = self.layout.max_scroll()
        self.scroll_target = clamp(self.scroll_target, 0.0, self._final_max_scroll())
        if self.scroll < -80.0 or self.scroll > ms + 240.0:
            self.scroll = clamp(self.scroll, 0.0, ms)
            self.scroll_v = 0.0

    def set_backdrop(self, canvas, lum, pos=(0, 0)):
        # A small hysteresis band avoids flicker when the brightness hovers near 50%.
        self.auto_light = lum > (0.47 if getattr(self, "auto_light", False) else 0.55)
        self._static_key = None
        self.backdrop = canvas
        self.backdrop_lum = float(lum)
        self.backdrop_pos = (int(pos[0]), int(pos[1]))

    def tick(self, dt):
        """Advance every running animation by dt seconds. Returns True while still moving."""
        target = NAV_POS.get(self.page, 0.0)
        if self.reduced:
            self.nav_pos, self.nav_v = target, 0.0
            self.anim = {}
            self._sync_targets()
            for a in self.anim.values():
                a["p"] = 1.0
            self.file_in.clear()
            self.lift = self.lift_v = self.scroll_v = 0.0
            self.sweep_t = -1.0
            self.pointer_a = self.pointer_target = 0.0
            self.fade = {self._fade_name(self.hover): 1.0} if self.hover else {}
            self.press = {self._fade_name(self.pressed): [1.0, 0.0]} if self.pressed else {}
            self._update_layout()
            self.scroll = self.scroll_target = clamp(self.scroll_target, 0.0, self.layout.max_scroll())
            return False
        moving = False
        if self.nav_pos != target or self.nav_v:
            self.nav_pos, self.nav_v = spring_integrate(self.nav_pos, self.nav_v, target, *SPR_NAV, dt)
            if spring_settled(self.nav_pos, target, self.nav_v):
                self.nav_pos, self.nav_v = target, 0.0
            else:
                moving = True
        self._sync_targets()
        # 1. list expansion springs (p may briefly exceed 1 for a bouncy landing)
        for k in list(self.anim.keys()):
            a = self.anim[k]
            a["p"], a["v"] = spring_integrate(a["p"], a["v"], a["target"], a["k"], a["c"], dt)
            if a["target"] <= 0.0:
                if a["p"] < 0.004 and abs(a["v"]) < 0.08:
                    del self.anim[k]
                    continue
                if a["p"] < -0.06:
                    a["p"] = -0.06
                    a["v"] = 0.0
            else:
                if abs(a["p"] - 1.0) < 0.0012 and abs(a["v"]) < 0.015:
                    a["p"] = 1.0
                    a["v"] = 0.0
                    continue
            moving = True
        # 2. staggered file entrance
        for k in list(self.file_in.keys()):
            s = self.file_in[k]
            if s[2] > 0.0:
                s[2] -= dt
                moving = True
                continue
            s[0], s[1] = spring_integrate(s[0], s[1], 1.0, s[3], s[4], dt)
            if abs(s[0] - 1.0) < 0.004 and abs(s[1]) < 0.03:
                del self.file_in[k]
                continue
            moving = True
        # 3. hover fades (exponential ease-out)
        hov = self._fade_name(self.hover)
        for n in set(self.fade) | ({hov} if hov else set()):
            tgt = 1.0 if n == hov else 0.0
            cur = self.fade.get(n, 0.0)
            if cur == tgt:
                continue
            cur += (tgt - cur) * (1.0 - math.exp(-dt / 0.055))
            if abs(tgt - cur) < 0.012:
                cur = tgt
            if cur == 0.0:
                self.fade.pop(n, None)
            else:
                self.fade[n] = cur
                if cur != tgt:
                    moving = True
        # 4. press squish springs
        pr_name = self._fade_name(self.pressed)
        for n in set(self.press) | ({pr_name} if pr_name else set()):
            s = self.press.get(n)
            if s is None:
                s = [0.0, 0.0]
                self.press[n] = s
            tgt = 1.0 if n == pr_name else 0.0
            if s[0] == tgt and s[1] == 0.0:
                if tgt == 0.0:
                    self.press.pop(n, None)
                continue
            s[0], s[1] = spring_integrate(s[0], s[1], tgt, SPR_PRESS[0], SPR_PRESS[1], dt)
            if spring_settled(s[0], tgt, s[1], 0.005, 0.05):
                s[0] = tgt
                s[1] = 0.0
                if tgt == 0.0:
                    self.press.pop(n, None)
            else:
                moving = True
        # 5. scroll glide with rubber band
        if abs(self.scroll - self.scroll_target) > 0.05 or abs(self.scroll_v) > 0.5:
            self.scroll, self.scroll_v = spring_integrate(self.scroll, self.scroll_v, self.scroll_target,
                                                          SPR_SCROLL[0], SPR_SCROLL[1], dt)
            if abs(self.scroll - self.scroll_target) < 0.12 and abs(self.scroll_v) < 0.8:
                self.scroll = self.scroll_target
                self.scroll_v = 0.0
            else:
                moving = True
        else:
            self.scroll = self.scroll_target
            self.scroll_v = 0.0
        # 6. drag lift
        lt = 1.0 if self.dragging else 0.0
        if self.lift != lt or self.lift_v != 0.0:
            self.lift, self.lift_v = spring_integrate(self.lift, self.lift_v, lt, SPR_LIFT[0], SPR_LIFT[1], dt)
            if spring_settled(self.lift, lt, self.lift_v, 0.004, 0.04):
                self.lift = lt
                self.lift_v = 0.0
            else:
                moving = True
        # 7. pointer glint fade
        if self.pointer_a != self.pointer_target:
            self.pointer_a += (self.pointer_target - self.pointer_a) * (1.0 - math.exp(-dt / 0.10))
            if abs(self.pointer_a - self.pointer_target) < 0.01:
                self.pointer_a = self.pointer_target
            else:
                moving = True
        # 8. expand light sweep
        if self.sweep_t >= 0.0:
            self.sweep_t += dt / 0.60
            if self.sweep_t >= 1.0:
                self.sweep_t = -1.0
            else:
                moving = True
        self._update_layout()
        # clamp against the settled range: the transient layout is shorter while a list is still growing
        self.scroll_target = clamp(self.scroll_target, 0.0, self._final_max_scroll())
        return moving

    # ------------------------------------------------------------ hit testing (logical window coords)
    @staticmethod
    def _fade_name(hit):
        if hit is None:
            return None
        kind = hit[0]
        if kind == "btn":
            return "btn:" + hit[1]
        if kind == "row":
            return "row:" + hit[1]
        if kind == "file":
            return "file:%s:%d" % (hit[1], hit[2])
        if kind == "reveal":
            return "reveal:%s:%d" % (hit[1], hit[2])
        return None

    def nav(self):
        width = (self.card_w - F_ROW_INSET * 2) / 4.3
        y = F_PAD_TOP + F_HEADER_H + self.layout.rows_view_h + 9
        for i, (name, text) in enumerate((("all", "分类"), ("favorites", "收藏"),
                                          ("recent", "最近"), ("manage", "整理中心"))):
            yield name, text, F_PAD_X + F_ROW_INSET + width * i, y, width * (1.3 if i == 3 else 1)

    def scroll_metrics(self):
        lay = self.layout
        track_y = F_PAD_TOP + F_HEADER_H + 8
        height = lay.rows_view_h - 16
        bar_h = max(26, height * lay.rows_view_h / max(1, lay.content_h))
        travel = max(0, height - bar_h)
        pos = clamp(self.view_scroll() / max(1, lay.max_scroll()), 0, 1)
        return track_y, travel, track_y + travel * pos, bar_h

    def hit(self, lx, ly):
        lay = self.layout
        if lay is None:
            return None
        cx, cy = float(F_PAD_X), float(F_PAD_TOP)
        if not (cx <= lx <= cx + self.card_w and cy <= ly <= cy + lay.card_h):
            return None
        if ly >= cy + F_HEADER_H + lay.rows_view_h:
            for name, _, x, y, width in self.nav():
                if x <= lx < x + width and y <= ly <= y + 34:
                    return ("btn", name)
            return ("other",)
        for name, (bx, by, bw, bh) in self.btn_rects.items():
            if bx <= lx <= bx + bw and by <= ly <= by + bh:
                return ("btn", name)
        if ly < cy + F_HEADER_H:
            return ("header",)
        rows_top = cy + F_HEADER_H
        if rows_top <= ly < rows_top + lay.rows_view_h:
            if lay.max_scroll() > 0.5 and lx >= cx + self.card_w - F_ROW_INSET:
                return ("scroll",)
            yy = ly - rows_top + self.view_scroll()
            ix = cx + F_ROW_INSET
            iw = self.card_w - 2 * F_ROW_INSET
            for item in lay.items:
                if item["y"] <= yy < item["y"] + item["h"]:
                    return ("row", item["key"]) if ix <= lx <= ix + iw else ("other",)
                if (item["list_y"] is not None and item["vis_h"] > 0.0
                        and item["list_y"] <= yy < item["list_y"] + min(item["vis_h"], item["list_h"])):
                    lx0 = ix + 8.0
                    lw = iw - 16.0
                    ly0 = item["list_y"] + F_LIST_PAD
                    if yy < ly0 or lx < lx0 or lx > lx0 + lw:
                        return ("other",)
                    idx = int((yy - ly0) // F_FILE_H)
                    files = item["files"]
                    if 0 <= idx < len(files) and yy < ly0 + len(files) * F_FILE_H:
                        spring = self.file_in.get((item["key"], idx))
                        if item["p"] <= 0.3 or (spring and spring[0] < 0.25):
                            return ("other",)
                        rbx = lx0 + lw - 36.0
                        rby = ly0 + idx * F_FILE_H + (F_FILE_H - 26.0) / 2.0
                        if rbx <= lx <= rbx + 26.0 and rby <= yy <= rby + 26.0:
                            return ("reveal", item["key"], idx)
                        return ("file", item["key"], idx)
                    return ("other",)
            return ("other",)
        return ("other",)

    # ------------------------------------------------------------ shadow
    def _draw_shadow(self, p, fw, fh, cx, cy, cw, ch, th):
        s = self.s
        lift = self.lift
        # Translate a single penumbra while dragging, never rebuild it per spring frame.
        h_src = max(fh, int(round((F_PAD_TOP + self.max_card_h + F_PAD_BOTTOM) * s)))
        key = (fw, h_src)
        if self._shadow is None or self._shadow[1] != key:
            cv = Canvas(fw, h_src)
            gg = cv.graphics()
            _g.GdipSetSmoothingMode(gg, 4)
            _g.GdipSetPixelOffsetMode(gg, 2)
            # HighSpeed compositing: plain alpha fills look the same and build ~13x faster than HighQuality
            _g.GdipSetCompositingQuality(gg, 1)
            _g.GdipGraphicsClear(gg, 0)
            ch_src = h_src / s - F_PAD_TOP - F_PAD_BOTTOM

            def layer(grow, dy, alpha):
                x = (cx - grow) * s
                y = (cy + dy - grow * 0.6) * s
                w = (cw + 2 * grow) * s
                h = (ch_src + 2 * grow) * s
                r = max(0.5, (F_R_CARD + grow) * s)
                path = make_smooth_rr(x, y, w, h, r)
                b = VP()
                _g.GdipCreateSolidFill(argb(alpha, 2, 4, 12), ctypes.byref(b))
                _g.GdipFillPath(gg, b, path)
                _g.GdipDeleteBrush(b)
                _g.GdipDeletePath(path)

            # A feathered penumbra instead of an opaque silhouette under the glass.
            for grow, opacity in ((14, 3), (11, 5), (8, 8), (5, 12), (3, 15), (1, 20), (-1, 24)):
                layer(grow, 5, opacity)
            # no GdipDeleteGraphics here: Canvas.dispose() deletes the cached context, and
            # deleting it twice crashed the widget the moment a shadow cache entry was replaced
            if self._shadow is not None:
                self.retire(self._shadow[0])   # dispose once idle: deleting it mid-motion can stall
            self._shadow = (cv, key)
        cv = self._shadow[0]
        # This is the first layer of a blank frame. Copy its top and bottom
        # bands directly, without compositing a large alpha mask onto zeroes.
        dy = int(clamp(round(lift * 4 * s), 0, fh))
        stride = fw * 4
        src, dst = ctypes.addressof(cv.buf), ctypes.addressof(self._out.buf)
        if dy:
            ctypes.memset(dst, 0, dy * stride)
        band = min(fh, round((F_PAD_BOTTOM + F_SHADOW_DY + 20 + F_R_CARD) * s))
        top = fh - band if fh < cv.h else fh
        ctypes.memmove(dst + dy * stride, src, min(fh - dy, top) * stride)
        if top + dy < fh:
            ctypes.memmove(dst + (top + dy) * stride, src + (cv.h - band) * stride,
                           (fh - top - dy) * stride)

    # ------------------------------------------------------------ glass layers
    def _paint_glass(self, p, cx, cy, cw, ch, th, fast=False):
        """Tint veil, liquid glows, top sheen and bottom shade (clipped to the card by the caller).

        fast=True is used on frames where the card is mid-resize: the big top-left glow is then a
        1:1 blit of a pre-rendered sprite (analytic radial fills cost ~3 ms — most of the frame
        budget — and the spring only lasts a few frames, where the sprite is visually identical).
        """
        p.gradient_rect(cx, cy, cw, ch, [(0.0, th["veil_top"]), (0.45, th["veil_mid"]), (1.0, th["veil_bot"])], 90.0)
        if fast:
            self._blit_glow1(p, cx, cy, cw, th)
        else:
            p.radial(cx - cw * 0.18, cy - 80, cw * 1.15, ch * 0.5 + 140, th["glow1"], 0)
        self._blit_glow2(p, cx, cy, cw, ch, th)
        p.gradient_rect(cx, cy, cw, min(ch, 150.0), [(0.0, th["sheen_top"]), (0.45, th["sheen_mid"]), (1.0, 0)], 90.0)
        p.gradient_rect(cx, cy + ch - 130, cw, 130, [(0.0, 0), (1.0, th["shade_bot"])], 90.0)

    def _make_radial_sprite(self, w_px, h_px, color):
        """A premultiplied-alpha canvas holding a radial glow: colour at the centre fading to 0."""
        w2, h2 = max(2, int(round(w_px))), max(2, int(round(h_px)))
        cv = Canvas(w2, h2)
        gg = cv.graphics()
        _g.GdipSetSmoothingMode(gg, 4)
        _g.GdipSetPixelOffsetMode(gg, 2)
        _g.GdipSetCompositingQuality(gg, 1)
        _g.GdipGraphicsClear(gg, 0)
        path = make_ellipse_path(0.0, 0.0, float(w2), float(h2))
        b = VP()
        _g.GdipCreatePathGradientFromPath(path, ctypes.byref(b))
        _g.GdipSetPathGradientCenterColor(b, color)
        _g.GdipSetPathGradientCenterPoint(b, ctypes.byref(PointF(w2 * 0.5, h2 * 0.5)))
        cols = (ctypes.c_uint * 1)(0)
        cnt = ctypes.c_int(1)
        _g.GdipSetPathGradientSurroundColorsWithCount(b, cols, ctypes.byref(cnt))
        _g.GdipFillEllipse(gg, b, 0.0, 0.0, float(w2), float(h2))
        _g.GdipDeleteBrush(b)
        _g.GdipDeletePath(path)
        return cv

    def _glow1_sprite(self, cw, th):
        key = "light" if th is THEME_LIGHT else "dark"
        sp = self._glow1_sprites.get(key)
        if sp is None:
            sp = self._make_radial_sprite(cw * 1.15 * self.s, (F_MAX_CARD_H * 0.5 + 140.0) * self.s, th["glow1"])
            self._glow1_sprites[key] = sp
        return sp

    def _glow2_sprite(self, cw, th):
        key = "light" if th is THEME_LIGHT else "dark"
        sp = self._glow2_sprites.get(key)
        if sp is None:
            sp = self._make_radial_sprite(cw * 0.85 * self.s, 330.0 * self.s, th["glow2"])
            self._glow2_sprites[key] = sp
        return sp

    def _blit_glow1(self, p, cx, cy, cw, th):
        """Top-left glow, pre-rendered once per theme; a single 1:1 blit (~0.3 ms)."""
        sp = self._glow1_sprite(cw, th)
        x_px = int(round((cx - cw * 0.18) * self.s))
        y_px = int(round((cy - 80.0) * self.s))
        _g.GdipDrawImageRectRect(p.g, sp.bmp, x_px, y_px, sp.w, sp.h, 0, 0, sp.w, sp.h, UNIT_PIXEL, None, None, None)

    def _blit_glow2(self, p, cx, cy, cw, ch, th):
        """Bottom-right glow as a pre-rendered oval sprite and moved 1:1 (~0.2 ms vs ~2 ms radial fill)."""
        sp = self._glow2_sprite(cw, th)
        x_px = int(round((cx + cw * 0.34) * self.s))
        y_px = int(round((cy + ch - 130.0) * self.s))
        _g.GdipDrawImageRectRect(p.g, sp.bmp, x_px, y_px, sp.w, sp.h, 0, 0, sp.w, sp.h, UNIT_PIXEL, None, None, None)

    def prewarm(self):
        """Build the pointer mask once after the window appears, before the first input."""
        if not self.reduced and not self._glint_sprites:
            self._glint_sprite(5)

    def retire(self, canvas):
        """Dispose later: deleting a GDI+ canvas right after it was drawn can stall for many ms."""
        if canvas is not None:
            self._trash.append(canvas)

    def flush_trash(self):
        while self._trash:
            try:
                self._trash.pop().dispose()
            except Exception:
                pass

    def release_frames(self):
        """Discard large surfaces when in the tray. Keep fonts and the wallpaper crop."""
        if self._painter:
            self._painter.dispose()
            self._painter = None
        for sprites in (self._glint_sprites, self._glow1_sprites, self._glow2_sprites):
            for image in sprites.values():
                image.dispose()
            sprites.clear()
        if self._shadow:
            self._shadow[0].dispose()
            self._shadow = None
        self._static = self._static_key = None
        self._glint_mask = None
        if self._edges:
            for image in self._edges:
                image.dispose()
            self._edges = None
        if self._out:
            self._out.dispose()
            self._out = None
        self.flush_trash()

    def _glint_sprite(self, alpha):
        # A white premultiplied sprite has R = G = B = A. Keep a full-sized
        # mask and only remap its opacity when the pointer enters or leaves.
        # A moving pointer can then be composited 1:1, without resampling.
        if alpha not in self._glint_sprites:
            if not self._glint_sprites:
                size = round(340 * self.s)
                sp = self._make_radial_sprite(size, size, WHITE)
                self._glint_mask = bytes(sp.buf)
            else:
                _, sp = self._glint_sprites.popitem()
            lut = bytes((i * alpha + 127) // 255 for i in range(256))
            ctypes.memmove(sp.buf, self._glint_mask.translate(lut), len(self._glint_mask))
            self._glint_sprites[alpha] = sp
        return self._glint_sprites[alpha]

    def _draw_glint(self, p, x, y, size, alpha):
        if alpha > 0:
            sp = self._glint_sprite(int(min(255, alpha)))
            p.draw_canvas_at(sp, round(x * self.s), round(y * self.s))

    # ------------------------------------------------------------ main paint
    def render(self):
        s = self.s
        self._update_layout()
        lay = self.layout
        if self.force_theme == "light":
            th = THEME_LIGHT
        elif self.force_theme == "dark":
            th = THEME_DARK
        else:
            th = THEME_LIGHT if (self.backdrop is not None and self.auto_light) else THEME_DARK
        self.theme = th
        h_log = F_PAD_TOP + lay.card_h + F_PAD_BOTTOM
        w_px = int(round(self.W * s))
        h_px = int(round(h_log * s))
        # One persistent canvas at the tallest height the window can reach, drawn into from the
        # top. Recreating the canvas + GDI+ graphics context on every resize frame stalled the
        # first text draw of that frame for 10-20 ms; now the frame just uses the first h_px rows.
        h_cap = int(round((F_PAD_TOP + self.max_card_h + F_PAD_BOTTOM) * s))
        full_h = max(h_px, h_cap)
        if self._out is None or self._out.w != w_px or self._out.h < full_h:
            if self._painter is not None:
                self._painter.dispose()
                self._painter = None
            if self._out is not None:
                self._trash.append(self._out)   # dispose after the motion settles (GDI+ delete can stall)
                if len(self._trash) > 8:
                    self._trash.pop(0).dispose()
            self._out = Canvas(w_px, full_h, screen=self.screen)
            self._painter = GlassPainter(self._out.graphics(), s, self._fonts)
            self._painter.set_graphics_quality()
        out = self._out
        p = self._painter
        fw, fh = w_px, h_px
        self.out_w, self.out_h = fw, fh
        cx, cy, cw, ch = float(F_PAD_X), float(F_PAD_TOP), self.card_w, float(lay.card_h)
        key = (fw, fh, th is THEME_LIGHT, round(self.lift * 4 * s))
        # One reusable buffer caches composited glass, shadow and rims for the last size.
        if key == self._static_key:
            ctypes.memmove(out.buf, self._static, fw * fh * 4)
        else:
            self._draw_shadow(p, fw, fh, cx, cy, cw, ch, th)
            _st = p.save()
            p.clip_sr(cx, cy, cw, ch, F_R_CARD, 0)
            bd = self.backdrop
            if bd is not None and bd.w == fw and bd.h >= fh:
                p.draw_canvas_at(bd, 0, 0)
            elif bd is not None:
                p.draw_canvas_stretch(bd, fw, fh)
            else:
                p.fill_rect(0, 0, self.W, h_log, color=th["base_fill"])
            self._paint_glass(p, cx, cy, cw, ch, th, fast=True)
            p.restore(_st)
            # 3. rims / edge light
            rim = th["rim"]
            brush = p._linegrad(cx, cy, cw, ch, rim[0][1], rim[-1][1], 58.0, rim)
            p.stroke_sr(cx + 0.7, cy + 0.7, cw - 1.4, ch - 1.4, F_R_CARD - 0.7, brush=brush, width=1.3)
            if th["outer_line"]:
                p.stroke_sr(cx - 0.2, cy - 0.2, cw + 0.4, ch + 0.4, F_R_CARD + 0.2, color=th["outer_line"], width=0.8)
            if th["inner_rim"]:
                p.stroke_sr(cx + 2.4, cy + 2.4, cw - 4.8, ch - 4.8, F_R_CARD - 2.4, color=th["inner_rim"], width=0.9)

            if self._static is None or len(self._static) < fw * fh * 4:
                self._static = ctypes.create_string_buffer(out.w * out.h * 4)
            ctypes.memmove(self._static, out.buf, fw * fh * 4)
            self._static_key = key
            self._edges_ready = False
        _st = p.save()
        p.clip_sr(cx, cy, cw, ch, F_R_CARD, 0)
        # the glint uses a small pre-rendered radial sprite instead of an analytic radial brush
        if self.pointer_a > 0.01 and self.pointer is not None:
            px_, py_ = self.pointer
            r_ = 170.0
            self._draw_glint(p, px_ - r_, py_ - r_, r_ * 2.0, int(th["glint_a"] * self.pointer_a))
        # one soft band of light sweeps across when a list opens / refreshes
        if self.sweep_t >= 0.0:
            band = 170.0
            bx_ = cx - band + (cw + band * 2.0) * ease_in_out(self.sweep_t)
            p.gradient_rect(bx_ - band, cy, band * 2.0, ch,
                            [(0.0, 0), (0.5, with_alpha(WHITE, th["sweep_a"])), (1.0, 0)], 0.0)
        p.restore(_st)

        # 4. content
        self._draw_header(p, th, cx, cy, cw)
        self._draw_rows(p, th, cx, cy, cw, lay)
        self._draw_footer(p, th, cx, cy, cw, lay)
        return out

    # ------------------------------------------------------------ header
    def _draw_header(self, p, th, cx, cy, cw):
        folders = len(self.groups.get("文件夹", ()))
        files, folders = self.counts or (sum(map(len, self.groups.values())) - folders, folders)
        sub = "%d 个文件  ·  %d 个文件夹" % (files, folders)
        if not self.searching:
            p.text("桌面整理", cx + 20, cy + 13, cw - 174, 32, FONT_UI, 21.0, th["text"], bold=True,
                   align=0, linealign=0, shadow=(0, 0.8, th["text_shadow"]))
            p.text(sub, cx + 20, cy + 47, cw - 164, 22, FONT_UI, 12.0, th["text_soft"], align=0, linealign=0)
        glyphs = {"search": 0xE72B if self.searching else 0xE721,
                  "refresh": ICON_REFRESH, "pin": ICON_PIN, "close": ICON_CLOSE}
        for name in ("search", "refresh", "pin", "close"):
            bx, by, bw, bh = self.btn_rects[name]
            f = self.fade.get("btn:" + name, 0.0)
            pr = self.press_val("btn:" + name)
            scale = 1.0 - 0.10 * pr
            w2 = bw * scale
            h2 = bh * scale
            bx2 = bx + (bw - w2) / 2.0
            by2 = by + (bh - h2) / 2.0
            if name == "close" and f > 0.0:
                bg = mixc(th["btn_bg_hover"], argb(224, 236, 82, 82), f)
                icon_col = mixc(th["btn_icon_hover"], WHITE, f)
            elif name == "pin" and self.topmost:
                bg = mixc(th["pin_bg"], th["pin_bg_hover"], f)
                icon_col = th["pin_icon"]
            else:
                bg = mixc(th["btn_bg"], th["btn_bg_hover"], max(f, 0.55 * pr))
                icon_col = mixc(th["btn_icon"], th["btn_icon_hover"], max(f, 0.4 * pr))
            p.fill_sr(bx2, by2, w2, h2, w2 / 2.0, color=bg)
            p.stroke_sr(bx2 + 0.5, by2 + 0.5, w2 - 1, h2 - 1, (w2 - 1) / 2.0, color=th["btn_stroke"], width=0.8)
            p.text(chr(glyphs[name]), bx, by, bw, bh, FONT_ICON, 12.0 * (0.3 + 0.7 * scale), icon_col,
                   align=1, linealign=1)

    def _fade_edges(self, p, top, height, sv, maximum):
        """Cache two thin strips of the actual glass. Fade clipped rows back into it."""
        x = int((F_PAD_X + F_ROW_INSET - 2) * self.s)
        width = self.out_w - 2 * x
        depth = max(2, round(20 * self.s))
        y0, y1 = int(top * self.s), math.ceil((top + height) * self.s) - depth
        if not self._edges:
            self._edges = (Canvas(width, depth), Canvas(width, depth))
            self._edges_ready = False
            self._edge_tables = []
            for row in range(depth):
                alpha = 1.0 - ease_in_out(row / (depth - 1))
                self._edge_tables.append(bytes(round(i * alpha) for i in range(256)))
        if not self._edges_ready:
            for image, offset, invert in zip(self._edges, (y0, y1), (False, True)):
                address = ctypes.addressof(self._static) + (offset * self.out_w + x) * 4
                dst = memoryview(image.buf).cast("B")
                stride = width * 4
                for row in range(depth):
                    lut = self._edge_tables[depth - 1 - row if invert else row]
                    src = ctypes.string_at(address + row * self.out_w * 4, stride)
                    dst[row * stride:(row + 1) * stride] = src.translate(lut)
            self._edges_ready = True
        if sv > .5:
            p.draw_canvas_at(self._edges[0], x, y0)
        if maximum - sv > .5:
            p.draw_canvas_at(self._edges[1], x, y1)

    # ------------------------------------------------------------ rows
    def _draw_rows(self, p, th, cx, cy, cw, lay):
        rows_top = cy + F_HEADER_H
        view_h = lay.rows_view_h
        if lay.empty:
            cyc = rows_top + view_h / 2.0
            title, detail = self.empty_message or {
                "favorites": ("还没有收藏", "右键点击文件或文件夹，选择「加入收藏」"),
                "recent": ("还没有最近文件", "这里显示最近修改的 30 个文件"),
            }.get(self.page, ("桌面很清爽", "文件放到桌面后会自动归类"))
            p.text(title, cx, cyc - 15, cw, 24, FONT_UI, 14.0, th["text_soft"], align=1, linealign=1)
            p.text(detail, cx, cyc + 11, cw, 20, FONT_UI, 11.0, th["text_dim"], align=1, linealign=1)
            return
        sv = self.view_scroll()
        _st = p.save()
        p.clip_rect(cx, rows_top, cw, view_h, 0)
        # Do all culling in logical coordinates. GDI+ rasterizes clip paths
        # before intersecting them, even if most of the list is offscreen.
        limit = rows_top + view_h
        for item in lay.items:
            iy = rows_top + (item["y"] - sv)
            if iy > limit + 2:
                break
            if iy + item["h"] >= rows_top - 2:
                self._draw_row(p, th, item, iy, cx, cw)
            if item["list_y"] is not None:
                y = rows_top + (item["list_y"] - sv)
                bottom = y + min(item["vis_h"], item["list_h"])
                if bottom > rows_top and y < limit and item["vis_h"] > 0.8:
                    self._draw_list(p, th, item, y, cx, cw, rows_top, limit, bottom)
        p.restore(_st)
        ms = lay.max_scroll()
        if ms > 0.5 and view_h > 60:
            self._fade_edges(p, rows_top, view_h, sv, ms)
            track_x = cx + cw - 7.8
            _, _, bar_y, bar_h = self.scroll_metrics()
            p.fill_sr(track_x, bar_y, 3.2, bar_h, 1.6, color=th["scrollbar"])

    def _draw_row(self, p, th, item, y, cx, cw):
        key = item["key"]
        x = cx + F_ROW_INSET
        w = cw - 2 * F_ROW_INSET
        h = float(F_ROW_H)
        r = float(F_ROW_R)
        exp = item["p"]
        hov = self.fade.get("row:" + key, 0.0)
        pr = self.press_val("row:" + key)
        inset = 1.8 * max(-0.5, pr)
        px0, py0, pw, ph, prr = x + inset, y + inset, w - 2.0 * inset, h - 2.0 * inset, r - inset
        a_top = int(clamp(th["pill_top"] + th["pill_hover_add"] * hov + th["pill_exp_add"] * exp + 16.0 * pr, 0, 255))
        a_bot = int(clamp(th["pill_bot"] + th["pill_hover_bot_add"] * hov + th["pill_exp_bot_add"] * exp + 10.0 * pr, 0, 255))
        p.gradient_sr(px0, py0, pw, ph, prr, [(0.0, with_alpha(th["pill_c"], a_top)), (1.0, with_alpha(th["pill_c"], a_bot))], 90.0)
        p.stroke_sr(px0 + 0.5, py0 + 0.5, pw - 1, ph - 1, prr - 0.5,
                    brush=p._linegrad(px0, py0, pw, ph, th["pill_stroke_top"], th["pill_stroke_bot"], 90.0), width=0.9)
        # coloured icon badge
        bs = float(F_BADGE) * (1.0 + 0.06 * hov - 0.08 * pr)
        br = float(F_BADGE_R) * (bs / F_BADGE)
        bx = x + 9.0 + (F_BADGE - bs) / 2.0
        by = y + (h - bs) / 2.0
        c1 = rgb(item["c1"])
        c2 = rgb(item["c2"])
        p.gradient_sr(bx, by, bs, bs, br, [(0.0, c1), (1.0, c2)], 90.0)
        _st = p.save()
        p.clip_sr(bx, by, bs, bs, br, 1)
        p.gradient_rect(bx, by, bs, bs * 0.52, [(0.0, argb(96, 255, 255, 255)), (1.0, argb(0, 255, 255, 255))], 90.0)
        p.restore(_st)
        p.stroke_sr(bx + 0.5, by + 0.5, bs - 1, bs - 1, br - 0.5, color=argb(92, 255, 255, 255), width=0.8)
        label = item["badge"]
        fs = 10.4 if len(label) <= 3 else 8.6
        p.text(label, bx, by + 0.4, bs, bs, FONT_BADGE, fs, argb(250, 255, 255, 255), bold=True,
               align=1, linealign=1, shadow=(0, 0.7, argb(88, 0, 0, 0)))
        # name
        nx = bx + bs + 11.5
        nw = x + w - nx - 76.0
        p.text(key, nx, y - 0.5, nw, h, FONT_UI, 15.2, th["text"], bold=True, align=0, linealign=1,
               trimming=3, shadow=(0, 0.8, th["text_shadow"]))
        # count
        cnt = str(item["count"])
        chx = x + w - 21.0 + 2.2 * hov
        chy = y + h / 2.0
        p.text(cnt, chx - 68.0, y, 55.0, h, FONT_NUM, 12.0, th["text_soft"], align=2, linealign=1)
        # chevron (drawn upright, rotated around its own centre)
        ang = math.radians(90.0 * clamp(exp, 0.0, 1.2))
        ca, sa = math.cos(ang), math.sin(ang)

        def rot(px_, py_):
            return (chx + px_ * ca - py_ * sa, chy + px_ * sa + py_ * ca)

        q1 = rot(-2.4, -4.5)
        q2 = rot(2.1, 0.0)
        q3 = rot(-2.4, 4.5)
        ccol = mixc(th["chevron_dim"], th["chevron"], max(hov, exp))
        _st = p.save()
        p.translate(chx, chy)
        p.line(q1[0] - chx, q1[1] - chy, q2[0] - chx, q2[1] - chy, ccol, 1.8)
        p.line(q2[0] - chx, q2[1] - chy, q3[0] - chx, q3[1] - chy, ccol, 1.8)
        p.restore(_st)

    def _draw_list(self, p, th, item, y, cx, cw, top, limit, bottom):
        lx = cx + F_ROW_INSET + 8.0
        lw = cw - 2 * F_ROW_INSET - 16.0
        full = item["list_h"]
        # Extend the visible panel by one corner at each side. A cap only
        # enters the viewport when the real first/last item does. Preserve
        # the original gradient at the cropped ends as the user scrolls.
        margin = F_LIST_R * 2
        start = max(y, top - margin)
        stop = min(y + full, limit + margin)
        height = stop - start
        c0 = mixc(th["list_top"], th["list_bot"], (start - y) / full)
        c1 = mixc(th["list_top"], th["list_bot"], (stop - y) / full)
        state = p.save()
        p.clip_rect(lx, max(y, top), lw, min(bottom, limit) - max(y, top), 1)
        p.gradient_sr(lx, start, lw, height, F_LIST_R, [(0.0, c0), (1.0, c1)], 90.0)
        p.stroke_sr(lx + 0.5, start + 0.5, lw - 1, height - 1, F_LIST_R - 0.5,
                    color=th["list_stroke"], width=0.8)
        p.clip_sr(lx, start, lw, height, F_LIST_R, 1)
        if y + 13 > top:
            p.gradient_rect(lx, y, lw, 13.0, [(0.0, th["list_shadow"]), (1.0, 0)], 90.0)
        alpha = clamp((item["p"] - 0.3) / 0.55, 0.0, 1.0)
        if alpha > 0:
            origin = y + F_LIST_PAD
            first = max(0, math.floor((top - origin) / F_FILE_H) - 1)
            end = min(len(item["files"]), math.ceil((min(bottom, limit) - origin) / F_FILE_H))
            for idx in range(first, end):
                self._draw_file(p, th, item, idx, lx, lw, origin + idx * F_FILE_H, alpha)
        p.restore(state)

    def _draw_file(self, p, th, item, idx, lx, lw, fy, af):
        key = item["key"]
        f = item["files"][idx]
        # staggered entrance: each row rises a few px and fades in on its own spring
        fi = self.file_in.get((key, idx))
        if fi is not None:
            fin = 0.0 if fi[2] > 0.0 else clamp(fi[0], 0.0, 1.12)
        else:
            fin = af
        fy2 = fy + (1.0 - min(1.0, fin)) * 11.0
        fa = af * clamp(fin * 1.25, 0.0, 1.0)
        fh = self.fade.get("file:%s:%d" % (key, idx), 0.0)
        rh = self.fade.get("reveal:%s:%d" % (key, idx), 0.0)
        fpr = self.press_val("file:%s:%d" % (key, idx))
        rpr = self.press_val("reveal:%s:%d" % (key, idx))
        if rh > 0.0:
            fh = max(0.0, fh - rh)
        hot = max(fh, 0.85 * fpr)
        if hot > 0.01 and fa > 0.0:
            k = clamp(hot, 0.0, 1.0)
            inset = 4.0 + 5.0 * (1.0 - k) + 1.0 * fpr
            p.fill_sr(lx + inset, fy2 + 1.0, lw - 2.0 * inset, F_FILE_H - 2.0, 14.0 - (inset - 4.0) * 0.6,
                      color=with_alpha(th["file_hover_c"], int(th["file_hover_a"] * hot * fa)))
        ext = "DIR" if f.get("folder") else (f.get("ext") or "").upper() or "FILE"
        if len(ext) > 4:
            ext = ext[:4]
        chip = 26.0
        cx0 = lx + 9.0
        cy0 = fy2 + (F_FILE_H - chip) / 2.0
        colors = COLORS.get(f.get("detail"), (item["c1"], item["c2"]))
        c1, c2 = map(rgb, colors)
        p.gradient_sr(cx0, cy0, chip, chip, 8.5, [(0.0, with_alpha(c1, int(235 * fa))), (1.0, with_alpha(c2, int(235 * fa)))], 90.0)
        p.text(ext, cx0, cy0 + 0.2, chip, chip, FONT_BADGE, 7.4 if len(ext) <= 3 else 6.2, argb(int(250 * fa), 255, 255, 255),
               bold=True, align=1, linealign=1, shadow=(0, 0.6, argb(int(80 * fa), 0, 0, 0)))
        nx = cx0 + chip + 9.0
        nw = lw - (nx - lx) - 38.0
        p.text(f["name"], nx, fy2 + 4.0, nw, 20, FONT_UI, 13.2, with_alpha(th["text"], int(248 * fa)),
               align=0, linealign=1, trimming=3, shadow=(0, 0.7, th["text_shadow"]))
        meta = "%s · %s" % ("文件夹" if f.get("folder") else fmt_size(f["size"]), fmt_time(f["mtime"]))
        if f.get("public"):
            meta += " · 公共桌面"
        p.text(meta, nx, fy2 + 23.0, nw, 18, FONT_UI, 10.5, with_alpha(th["text_dim"], int(th["meta_a"] * fa)),
               align=0, linealign=1, trimming=3)
        # reveal-in-Explorer button (shrinks a little while pressed)
        rs = 1.0 - 0.12 * rpr
        rw = 26.0 * rs
        rbx = lx + lw - 36.0 + (26.0 - rw) / 2.0
        rby = fy2 + (F_FILE_H - rw) / 2.0
        rk = max(rh, rpr)
        if rk > 0.01 and fa > 0.0:
            p.fill_sr(rbx, rby, rw, rw, rw / 2.0,
                      color=with_alpha(th["reveal_bg_c"], int((th["reveal_bg_a"] + 56 * rk) * fa)))
        ic = with_alpha(mixc(th["reveal_icon"], th["reveal_icon_hot"], rk), int((105 + 150 * rk) * fa))
        p.text(chr(ICON_FOLDER), rbx, rby, rw, rw, FONT_ICON, 11.0 * (0.35 + 0.65 * rs), ic, align=1, linealign=1)

    # ------------------------------------------------------------ footer
    def _draw_footer(self, p, th, cx, cy, cw, lay):
        if self.page in NAV_POS:
            _, _, start, top, step = next(self.nav())
            inset = 2 + self.press_val("btn:" + self.page) * 1.6
            stretch = min(7, abs(self.nav_v) * .45)
            left = max(start - 2, start + step * self.nav_pos - stretch)
            width = step + 2 * stretch - 2 * inset
            p.fill_round(left + inset, top + inset, width, 34 - 2 * inset, 16, color=th["btn_bg_hover"])
            p.stroke_round(left + inset + .5, top + inset + .5, width - 1, 33 - 2 * inset,
                           15, color=th["btn_stroke"], width=.8)
        for name, text, x, y, width in self.nav():
            active = name == self.page
            fade = self.fade.get("btn:" + name, 0)
            press = self.press_val("btn:" + name)
            inset = 2 + press * 1.6
            if not active and (fade or press or name == "manage"):
                color = mixc(th["btn_bg"] if name == "manage" else 0, th["btn_bg_hover"], max(fade, press * .7))
                p.fill_round(x + inset, y + inset, width - 2 * inset, 34 - 2 * inset, 16, color=color)
            p.text(text, x, y + press, width, 34, FONT_UI, 12.2, th["text"] if active or name == "manage"
                   else mixc(th["text_soft"], th["text"], fade), bold=active, align=1, linealign=1)


# ================================================================ Win32 constants / structs

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_SETCURSOR = 0x0020
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MOUSEWHEEL = 0x020A
WM_CAPTURECHANGED = 0x0215
WM_MOUSELEAVE = 0x02A3
WM_QUIT = 0x0012
WM_TIMER = 0x0113
WM_ERASEBKGND = 0x0014
WM_APP_BACKDROP = 0x8001
WM_APP_SUMMON = 0x8002
WM_APP_INDEX = 0x8003
WM_APP_TRAY = 0x8004
WM_APP_SEARCH_CLOSE = 0x8005
WM_SETTINGCHANGE = 0x001A
WM_DISPLAYCHANGE = 0x007E
WM_NULL = 0x0000

IDC_ARROW = 32512
IDC_HAND = 32649
CS_DBLCLKS = 0x0008
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOZORDER = 0x0004
HWND_TOP = 0
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
MONITOR_DEFAULTTONEAREST = 2
ULW_ALPHA = 2
AC_SRC_OVER = 0
AC_SRC_ALPHA = 1
WDA_EXCLUDEFROMCAPTURE = 0x11
WDA_NONE = 0
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
SPI_GETWORKAREA = 0x0030
TME_LEAVE = 0x00000002
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
MF_CHECKED = 0x0008
BITMAPINFOHEADER_SIZE = ctypes.sizeof(BITMAPINFOHEADER)

CAPTURE_MS = 2500      # backdrop refresh cadence (identical frames are skipped)

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

_proto(_g, "GdipGetImageWidth", ctypes.c_int, VP, ctypes.POINTER(ctypes.c_uint))
_proto(_g, "GdipGetImageHeight", ctypes.c_int, VP, ctypes.POINTER(ctypes.c_uint))


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                ("hIcon", wt.HANDLE), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wt.DWORD)]


def make_dib(w, h):
    """32bpp top-down DIB section. Returns (mem_dc, hbitmap, old_bitmap, bits_address)."""
    screen_dc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bmi = BITMAPINFOHEADER()
    bmi.biSize = BITMAPINFOHEADER_SIZE
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    bits = VP()
    hbmp = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    user32.ReleaseDC(None, screen_dc)
    if not hbmp:
        gdi32.DeleteDC(mem_dc)
        return None, None, None, 0
    old = gdi32.SelectObject(mem_dc, hbmp)
    return mem_dc, hbmp, old, bits.value


def free_dib(mem_dc, hbmp, old):
    if mem_dc:
        if old:
            gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteDC(mem_dc)
    if hbmp:
        gdi32.DeleteObject(hbmp)


def _lo16(v):
    return ctypes.c_short(v & 0xFFFF).value


def _hi16(v):
    return ctypes.c_short((v >> 16) & 0xFFFF).value


# ---------------------------------------------------------------- screen capture + blur

def grab_raw(hwnd, x, y, w, h):
    """Capture the screen rectangle (excluding our own window) into an opaque Canvas."""
    if w < 8 or h < 8:
        return None
    if hwnd and not user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
        return None
    screen_dc = user32.GetDC(None)
    mem_dc = hbmp = old = None
    try:
        mem_dc, hbmp, old, bits = make_dib(w, h)
        if not mem_dc:
            return None
        if not gdi32.BitBlt(mem_dc, 0, 0, w, h, screen_dc, x, y, SRCCOPY | CAPTUREBLT):
            return None
        gdi32.GdiFlush()
        cv = Canvas(w, h)
        raw = (ctypes.c_char * (w * h * 4)).from_address(bits)
        mv = memoryview(cv.buf).cast("B")
        mv[:] = memoryview(raw).cast("B")[:]
        mv[3::4] = b"\xff" * (w * h)   # BitBlt leaves alpha undefined -> make opaque
    finally:
        free_dib(mem_dc, hbmp, old)
        user32.ReleaseDC(None, screen_dc)
        if hwnd:
            user32.SetWindowDisplayAffinity(hwnd, WDA_NONE)
    return cv


def grab_blurred_soft(hwnd, x, y, w, h, previous=None):
    """Capture the screen behind the widget and blur it: returns (opaque Canvas w x h, signature)
    or (None, None). The raw capture is freed before the blur runs so only one full-size canvas
    is alive at a time."""
    raw = grab_raw(hwnd, x, y, w, h)
    if raw is None:
        return None, None
    try:
        return blur_soft(raw, w, h, sat=0.92, previous=previous)
    finally:
        raw.dispose()


_proto(user32, "GetSysColor", wt.DWORD, ctypes.c_int)


class Wallpaper:
    """A monitor-sized, ~1/28 scale diffuse map. Decode once per wallpaper change."""
    def __init__(self):
        self.map = None
        self.key = None

    def dispose(self):
        if self.map:
            self.map.dispose()
        self.map = self.key = None

    def sample(self, x, y, w, h, generation):
        handle = user32.MonitorFromPoint(POINT(x + w // 2, y + 80), MONITOR_DEFAULTTONEAREST)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        sw, sh = r.right - r.left, r.bottom - r.top
        if sw <= 0 or sh <= 0:
            return None
        key = (generation, handle, sw, sh)
        if self.key != key:
            self.dispose()
            self.map = self._build(sw, sh)
            self.key = key
        src = self.map
        out = Canvas(w, h)
        g = out.graphics()
        _g.GdipSetInterpolationMode(g, 6)
        _g.GdipSetPixelOffsetMode(g, 2)
        _g.GdipSetCompositingQuality(g, 1)
        attrs = wrap_attrs()
        try:
            rc = _g.GdipDrawImageRectRect(g, src.bmp, 0, 0, w, h,
                    (x - r.left) * src.w / sw, (y - r.top) * src.h / sh,
                    w * src.w / sw, h * src.h / sh, UNIT_PIXEL, attrs, None, None)
            if rc:
                raise OSError("wallpaper crop failed: %d" % rc)
            return out
        except Exception:
            out.dispose()
            raise
        finally:
            _g.GdipDisposeImageAttributes(attrs)

    @staticmethod
    def _build(sw, sh):
        import winreg
        path = ctypes.create_unicode_buffer(32768)
        user32.SystemParametersInfoW(0x0073, len(path), path, 0)  # SPI_GETDESKWALLPAPER
        color = user32.GetSysColor(1)
        base = argb(255, color & 255, (color >> 8) & 255, (color >> 16) & 255)
        small = Canvas(max(8, sw // 28), max(8, sh // 28))
        _g.GdipGraphicsClear(small.graphics(), base)
        bmp = VP()
        if not path.value or _g.GdipCreateBitmapFromFile(path.value, ctypes.byref(bmp)) != 0:
            return small
        attrs = wrap_attrs()
        mid = None
        try:
            iw, ih = ctypes.c_uint(), ctypes.c_uint()
            _g.GdipGetImageWidth(bmp, ctypes.byref(iw))
            _g.GdipGetImageHeight(bmp, ctypes.byref(ih))
            iw, ih = iw.value, ih.value
            if not iw or not ih or iw * ih > 100_000_000:
                return small
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as key:
                    style = winreg.QueryValueEx(key, "WallpaperStyle")[0]
            except OSError:
                style = "10"
            scale = min(sw / iw, sh / ih) if style == "6" else max(sw / iw, sh / ih)
            if style == "0":
                scale = 1
            dw, dh = (sw, sh) if style == "2" else (iw * scale, ih * scale)
            mid = Canvas(small.w * 4, small.h * 4)
            g = mid.graphics()
            _g.GdipGraphicsClear(g, base)
            _g.GdipSetInterpolationMode(g, 7)
            _g.GdipSetPixelOffsetMode(g, 2)
            aw, ah = mid.w * dw / sw, mid.h * dh / sh
            _g.GdipDrawImageRectRect(g, bmp, (mid.w - aw) / 2, (mid.h - ah) / 2,
                                     aw, ah, 0, 0, iw, ih, UNIT_PIXEL, attrs, None, None)
            _gdiplus_scale(small, mid, small.w, small.h, 7, attrs)
            # Keep local colour variations but restrain vivid wallpapers behind text.
            saturate_small(small, 0.88)
            return small
        finally:
            if mid:
                mid.dispose()
            _g.GdipDisposeImageAttributes(attrs)
            _g.GdipDisposeImage(bmp)


class BlurThread(threading.Thread):
    """Coalesce requests and remember only backgrounds accepted by the UI."""

    def __init__(self, widget):
        super().__init__(daemon=True, name="glass-blur")
        self.widget = widget
        self.cond = threading.Condition()
        self.req = None
        self.result = None
        self.accepted = None
        self.wallpaper = Wallpaper()
        self.alive = True

    def request(self, x, y, w, h, token, mode, generation):
        with self.cond:
            self.req = (int(x), int(y), int(w), int(h), int(token), mode, generation)
            self.cond.notify()

    def stop(self):
        with self.cond:
            self.alive = False
            if self.result:
                self.result[0].dispose()
                self.result = None
            self.cond.notify_all()

    def take(self):
        with self.cond:
            res = self.result
            self.result = None
            return res

    def run(self):
        try:
            while True:
                with self.cond:
                    self.cond.wait_for(lambda: self.req is not None or not self.alive)
                    if not self.alive:
                        return
                    job, self.req = self.req, None
                try:
                    self.process(*job)
                except Exception as exc:
                    _log("background failed: %r" % exc)
        finally:
            self.wallpaper.dispose()

    def process(self, x, y, w, h, token, mode, generation):
        key = (x, y, w, h, mode, generation)
        old = self.accepted
        previous = old[1] if old and key == old[0] else None
        if mode == "wallpaper":
            if previous is not None:
                return
            out, sig = self.wallpaper.sample(x, y, w, h, generation), b"wallpaper"
        else:
            out, sig = grab_blurred_soft(self.widget.hwnd, x, y, w, h, previous)
        if out is None:
            return
        with self.cond:
            if not self.alive:
                out.dispose()
                return
            if self.result:
                self.result[0].dispose()
            self.result = (out, token, (key, sig))
        user32.PostMessageW(self.widget.hwnd, WM_APP_BACKDROP, 0, 0)


# ---------------------------------------------------------------- widget

_proto(kernel32, "GlobalAlloc", VP, wt.UINT, ctypes.c_size_t)
_proto(kernel32, "GlobalLock", VP, VP)
_proto(kernel32, "GlobalUnlock", wt.BOOL, VP)
_proto(kernel32, "GlobalFree", VP, VP)
_proto(user32, "OpenClipboard", wt.BOOL, wt.HWND)
_proto(user32, "CloseClipboard", wt.BOOL)
_proto(user32, "EmptyClipboard", wt.BOOL)
_proto(user32, "SetClipboardData", VP, wt.UINT, VP)


def copy_path(hwnd, path):
    text = ctypes.create_unicode_buffer(path)
    size = ctypes.sizeof(text)
    handle = kernel32.GlobalAlloc(2, size)
    try:
        ptr = kernel32.GlobalLock(handle)
        if ptr:
            ctypes.memmove(ptr, text, size)
            kernel32.GlobalUnlock(handle)
            if user32.OpenClipboard(hwnd):
                try:
                    if user32.EmptyClipboard() and user32.SetClipboardData(13, handle):
                        handle = None  # Windows owns CF_UNICODETEXT after success.
                        return
                finally:
                    user32.CloseClipboard()
    finally:
        if handle:
            kernel32.GlobalFree(handle)
    user32.MessageBoxW(hwnd, "剪贴板暂时不可用，请稍后重试。", "复制路径", 0x30)


_proto(_g, "GdipCreateHICONFromBitmap", ctypes.c_int, VP, ctypes.POINTER(wt.HICON))


def app_icon(size=40):
    """Blue glass tile with a white folder. Also used by the portable launchers."""
    cv = Canvas(size, size)
    p = GlassPainter(cv.graphics(), size / 40)
    p.set_graphics_quality()
    _g.GdipGraphicsClear(p.g, 0)
    p.gradient_sr(1, 1, 38, 38, 12, [(0, 0xff6268f5), (1, 0xff0caec6)], 50)
    p.stroke_sr(1.6, 1.6, 36.8, 36.8, 11.4, color=0x66ffffff, width=1.2)
    p.fill_sr(7, 10, 12, 12, 3, color=0xffe5f3ff)
    p.fill_sr(7, 13, 26, 17, 4, color=0xffe5f3ff)
    p.fill_round(8.3, 15.6, 23.4, 3, 1, color=0xff4285eb)
    p.gradient_sr(6.5, 17.3, 27, 13, 4, [(0, 0xffffffff), (1, 0xffcbecff)])
    p.dispose()
    return cv


_proto(user32, "SetFocus", wt.HWND, wt.HWND)
_proto(user32, "GetWindowTextW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_proto(user32, "SendMessageW", ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_proto(user32, "SetWindowRgn", ctypes.c_int, wt.HWND, wt.HANDLE, wt.BOOL)
_proto(user32, "UnregisterClassW", wt.BOOL, wt.LPCWSTR, wt.HINSTANCE)
_proto(gdi32, "CreateRoundRectRgn", wt.HANDLE, *([ctypes.c_int] * 6))
_proto(gdi32, "CreateFontW", wt.HANDLE, *([ctypes.c_int] * 13), wt.LPCWSTR)


class SearchField:
    """A real Unicode EDIT in an owned popup, so the layered window can stay non-activating.
    Windows handles input methods, selection and paste. No global keyboard hook is needed."""
    CLASS = "DesktopTidySearchField"

    def __init__(self, owner):
        self.owner = owner
        self.hwnd = self.edit = self.font = None
        self.proc = WNDPROC(self._proc)
        self.instance = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self.proc
        wc.hInstance = self.instance
        wc.lpszClassName = self.CLASS
        wc.hbrBackground = 6  # COLOR_WINDOW + 1
        if not user32.RegisterClassW(ctypes.byref(wc)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            px = lambda n: round(n * owner.s)
            w, h = px(owner.view.card_w - 174), px(36)
            x, y = self.position()
            self.hwnd = user32.CreateWindowExW(WS_EX_TOOLWINDOW, self.CLASS, "搜索桌面",
                        WS_POPUP, x, y, w, h, owner.hwnd, None, self.instance, None)
            if not self.hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            region = gdi32.CreateRoundRectRgn(0, 0, w+1, h+1, px(24), px(24))
            if region and not user32.SetWindowRgn(self.hwnd, region, True):
                gdi32.DeleteObject(region)
            self.edit = user32.CreateWindowExW(0, "EDIT", "", 0x50000080,
                        px(10), px(8), w - px(20), px(22), self.hwnd, None, self.instance, None)
            if not self.edit:
                raise ctypes.WinError(ctypes.get_last_error())
            self.font = gdi32.CreateFontW(-px(14), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, FONT_UI)
            user32.SendMessageW(self.edit, 0x30, self.font or 0, 1)  # WM_SETFONT
            user32.SendMessageW(self.edit, 0xc5, 128, 0)  # EM_SETLIMITTEXT
            tip = ctypes.create_unicode_buffer("搜索文件或文件夹")
            user32.SendMessageW(self.edit, 0x1501, 1, ctypes.addressof(tip))
            user32.ShowWindow(self.hwnd, 5)
            user32.SetForegroundWindow(self.hwnd)
            user32.SetFocus(self.edit)
        except Exception:
            self.close()
            raise

    def position(self):
        v = self.owner
        return v.x + round((F_PAD_X + 17)*v.s), v.y + round((F_PAD_TOP + 20)*v.s)

    def move(self):
        user32.SetWindowPos(self.hwnd, None, *self.position(), 0, 0,
                            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    def _proc(self, hwnd, msg, wp, lp):
        if msg == 0x111 and _hi16(wp) == 0x300 and self.edit:  # EN_CHANGE
            text = ctypes.create_unicode_buffer(130)
            user32.GetWindowTextW(self.edit, text, len(text))
            self.owner._query_changed(text.value)
            return 0
        if msg == WM_CLOSE:
            user32.PostMessageW(self.owner.hwnd, WM_APP_SEARCH_CLOSE, 0, 0)
            return 0
        if msg == WM_MOUSEWHEEL:
            self.owner._on_wheel(wp)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    def close(self):
        self.edit = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        if self.font:
            gdi32.DeleteObject(self.font)
        user32.UnregisterClassW(self.CLASS, self.instance)


class Widget:
    def __init__(self, desktop, data_dir, width=CARD_W_DEFAULT, custom=False):
        self.desktop = desktop
        self.data_dir = data_dir
        self.hwnd = None
        self.x = 0
        self.y = 0
        self.s = get_scale()
        self.topmost = True
        self.anim_on = False
        self.last_anim = 0.0
        self._fallback_next = 0.0
        self._hires = False
        self.tracking = False
        self.down = None          # [hit, cancelled]
        self.drag = None          # [dx, dy]
        self.menu_open = False
        self.cap_token = 0
        self.cap_xy = None
        self.last_cap_req = 0.0
        self._screen_dc = user32.GetDC(None)
        self._arrow = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
        self._hand = user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND))
        self._proc_cb = None
        st = self._load_state()
        self.topmost = bool(st.get("topmost", True))
        self.search = None
        self.query = ""
        self.tray = None
        self.hidden = False
        self.custom = custom
        self.window_class = window_class(desktop if custom else "")
        self.public = "" if custom else core.shell_folder(core.CSIDL_COMMON_DESKTOPDIRECTORY)
        self.order = st.get("order") if st.get("order") in ("mtime", "size") else "name"
        self.material = st.get("material") if st.get("material") in ("live", "plain") else "wallpaper"
        self.generation = 0
        self.page = "all"
        self.thumb_drag = None
        favorites = st.get("favorites")
        self.favorites = {x for x in favorites if isinstance(x, str)} if isinstance(favorites, list) else set()
        self.width = width
        self.compact = bool(st.get("compact", False))
        self.view = View({}, self.s, width=min(width, COMPACT_W) if self.compact else width,
                         topmost=self.topmost)
        self.view.screen = True
        self.view.empty_message = ("正在读取桌面…", "")
        self.view.reduced = bool(st.get("reduced", False))
        self.view.force_theme = st.get("theme") if st.get("theme") in ("dark", "light") else None
        self.thread = BlurThread(self)
        self.index = DesktopWatch(desktop, self.public, data_dir,
                                  lambda: user32.PostMessageW(self.hwnd, WM_APP_INDEX, 0, 0))

    # ------------------------------------------------------------ state
    def _state_file(self):
        return os.path.join(self.data_dir, "widget.json")

    def _load_state(self):
        try:
            with open(self._state_file(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_state(self):
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = self._state_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(dict(x=int(self.x), y=int(self.y), topmost=bool(self.topmost),
                               order=self.order, favorites=sorted(self.favorites), material=self.material,
                               theme=self.view.force_theme, compact=self.compact,
                               reduced=self.view.reduced), fh, ensure_ascii=False)
            os.replace(tmp, self._state_file())
        except Exception as exc:
            _log("save state: %r" % (exc,))

    def _work_area(self):
        wa = RECT()
        user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(wa), 0)
        if wa.right - wa.left < 200:
            wa.left, wa.top, wa.right, wa.bottom = 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        return wa

    def _place_initial(self, st):
        s = self.s
        self.view.max_card_h = float(F_MAX_CARD_H)
        self.view._update_layout()
        ww = int(round(self.view.W * s))
        wa = self._work_area()
        x, y = st.get("x"), st.get("y")
        try:
            x = int(x) if x is not None else None
            y = int(y) if y is not None else None
        except Exception:
            x = y = None
        vx = user32.GetSystemMetrics(76)
        vy = user32.GetSystemMetrics(77)
        vw = user32.GetSystemMetrics(78)
        vh = user32.GetSystemMetrics(79)
        if x is None or y is None or x < vx - ww or x > vx + vw - 80 or y < vy - 4 or y > vy + vh - 120:
            x = wa.right - ww - int(20 * s)
            y = wa.top + int(48 * s)
        self.x, self.y = self.clamp_pos(int(x), int(y))
        self.view.max_card_h = self._max_card_h_for(self.y)
        self.view._update_layout()

    def _max_card_h_for(self, win_y):
        s = self.s
        wa = self._monitor_work_area_at(self.x + int(round(self.view.W * s)) // 2, win_y + 60)
        avail = (wa.bottom - win_y) / s - F_PAD_TOP - F_PAD_BOTTOM - 8.0
        return clamp(avail, 220.0, float(COMPACT_H if self.compact else F_MAX_CARD_H))

    def _toggle_compact(self):
        self._end_search()
        self.compact = not self.compact
        right = self.x + round(self.view.W * self.s)
        self.view.set_width(min(self.width, COMPACT_W) if self.compact else self.width)
        self.x, self.y = self.clamp_pos(right - round(self.view.W * self.s), self.y)
        self.view.max_card_h = self._max_card_h_for(self.y)
        self.view.clamp_scroll()
        self.view.hover = None
        self.view.clear_pointer()
        self.view.trigger_sweep()
        self.cap_token += 1
        self.thread.accepted = None
        self._kick()

    def _monitor_work_area_at(self, px, py):
        try:
            hmon = user32.MonitorFromPoint(POINT(int(px), int(py)), MONITOR_DEFAULTTONEAREST)
            if hmon:
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    if mi.rcWork.right - mi.rcWork.left >= 200 and mi.rcWork.bottom - mi.rcWork.top >= 200:
                        return mi.rcWork
        except Exception:
            pass
        return self._work_area()

    def _min_win_h_px(self):
        return int(round((F_PAD_TOP + F_HEADER_H + F_MIN_ROWS_H + F_FOOTER_H + F_PAD_BOTTOM) * self.s))

    def clamp_pos(self, x, y):
        """Keep the whole card inside its monitor's work area, so drags can never lose the widget off-screen."""
        s = self.s
        ww = int(round(self.view.W * s))
        wh = self._min_win_h_px()
        x, y = int(x), int(y)
        wa = self._monitor_work_area_at(x + ww // 2, y + min(60, wh // 2))
        pad_x = F_PAD_X * s
        x_min = int(math.floor(wa.left - pad_x))
        x_max = int(math.ceil(wa.right - pad_x - self.view.card_w * s))
        y_min = int(math.floor(wa.top - F_PAD_TOP * s))
        y_max = int(wa.bottom - wh)
        if x_max < x_min:
            x_min = x_max = wa.left
        if y_max < y_min:
            y_min = y_max = wa.top
        return int(clamp(x, x_min, x_max)), int(clamp(y, y_min, y_max))

    # ------------------------------------------------------------ window
    def _create_window(self):
        hinst = kernel32.GetModuleHandleW(None)
        self._proc_cb = WNDPROC(self._wndproc)
        wc = WNDCLASSW()
        wc.style = CS_DBLCLKS
        wc.lpfnWndProc = self._proc_cb
        wc.hInstance = hinst
        wc.hCursor = self._arrow
        wc.lpszClassName = self.window_class
        user32.RegisterClassW(ctypes.byref(wc))
        ex = WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        self.hwnd = user32.CreateWindowExW(ex, self.window_class, "桌面整理", WS_POPUP,
                                           self.x, self.y, 64, 64, None, None, hinst, None)
        if not self.hwnd:
            raise OSError("CreateWindowExW failed: %d" % ctypes.get_last_error())
        if self.topmost:
            user32.SetWindowPos(self.hwnd, wt.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    # ------------------------------------------------------------ rendering
    def _present(self):
        if not self.hwnd or self.hidden:
            return
        out = self.view.render()
        ww, wh = self.view.out_w, self.view.out_h
        mem_dc = out.dib[0]
        pt_dst = POINT(self.x, self.y)
        sz = SIZE(ww, wh)
        pt_src = POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(self.hwnd, self._screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
                                   mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA)
        return out

    def _kick(self):
        """Start the vsync-paced animation loop in run(). The loop starts on the next iteration
        after the current message handler returns, so nothing re-enters the window proc."""
        if not self.anim_on and self.hwnd and not self.hidden:
            self.anim_on = True
            self.last_anim = time.perf_counter()
            self._fallback_next = 0.0
            if dwmapi is None and winmm is not None:
                # no DWM to pace us: 1 ms timer resolution keeps time.sleep() on 60 Hz boundaries
                winmm.timeBeginPeriod(1)
                self._hires = True

    def _wait_frame(self):
        """Block until the next composition frame (display vsync) so frames land evenly at 60 fps."""
        if dwmapi is not None:
            try:
                if dwmapi.DwmFlush() == 0:
                    return
            except Exception:
                pass
        now = time.perf_counter()
        if self._fallback_next <= now:
            self._fallback_next = now
        self._fallback_next += 1.0 / 60.0
        delay = self._fallback_next - now
        if delay > 0.0005:
            time.sleep(delay)

    def _on_anim(self):
        now = time.perf_counter()
        dt = clamp(now - self.last_anim, 0.001, 0.05)
        self.last_anim = now
        moving = self.view.tick(dt)
        self._present()
        if not moving:
            self.anim_on = False
            if self._hires and winmm is not None:
                winmm.timeEndPeriod(1)
                self._hires = False
            self.view.flush_trash()
            self._request_capture(force=self.material == "wallpaper" or self.cap_xy != (self.x, self.y))

    # ------------------------------------------------------------ backdrop capture
    def _request_capture(self, force=False):
        if self.hidden or not self.hwnd or self.menu_open or self.view._out is None or self.material == "plain":
            return
        # Never let a capture/blur run on the worker while the animation loop is presenting
        # frames: the worker's GDI+ work holds the graphics lock the render thread needs, and a
        # burst of dropped frames looks like stutter. _on_anim() asks for a capture as soon as
        # the springs settle, so anything requested now is picked up moments later anyway.
        if self.anim_on:
            return
        now = time.perf_counter()
        if not force and (now - self.last_cap_req) < 0.25:
            return
        ww = self.view.out_w
        wh = self.view._out.h if self.material == "wallpaper" else self.view.out_h
        key = (self.x, self.y, ww, wh, self.material, self.generation)
        if self.material == "wallpaper" and self.thread.accepted and key == self.thread.accepted[0]:
            return
        if self.material == "live" and not force and now - self.last_cap_req < CAPTURE_MS / 1000 * .95:
            return
        self.cap_token += 1
        self.cap_xy = (self.x, self.y)
        self.last_cap_req = now
        self.thread.request(self.x, self.y, ww, wh, self.cap_token, self.material, self.generation)

    def _on_backdrop(self):
        res = self.thread.take()
        if res is None:
            return
        canvas, token, key = res
        if not self.hidden and token == self.cap_token and self.cap_xy == (self.x, self.y) and canvas.w >= 8 and canvas.h >= 8:
            self.thread.accepted = key
            old = self.view.backdrop
            lum = luminance_of(canvas, y1=min(.9, .9 * self.view.out_h / canvas.h))
            self.view.set_backdrop(canvas, lum, (0, 0))
            if old is not None and old is not canvas:
                if self.anim_on:
                    self.view.retire(old)
                else:
                    old.dispose()
            # while animating, the frame that is due right now renders with the fresh backdrop,
            # so skip the extra present (two full renders in one vsync interval would overrun)
            if not self.anim_on:
                self._present()
                self.view.flush_trash()
        else:
            if self.anim_on:
                self.view.retire(canvas)
            else:
                canvas.dispose()

    # ------------------------------------------------------------ data refresh
    def _scan_now(self, refresh=False):
        self.index.request(self.order, self.favorites, self.page, self.query, refresh)

    def _query_changed(self, query):
        self.query = query
        self.view.scroll_target = self.view.scroll = self.view.scroll_v = 0
        self._scan_now()

    def _end_search(self, page="all"):
        if self.search:
            self.search.close()
            self.search = None
            self.view.searching = False
            self.page = page
            self._query_changed("")
            self._kick()

    def _dispatch(self, msg):
        if self.search and msg.hwnd == self.search.edit and msg.message == 0x100:
            if msg.wParam == 27:
                self._end_search()
                return
            if msg.wParam == 13:
                hit = self.view.layout.item("搜索结果")
                if (hit and len(hit["files"]) == 1 and self.query.strip()
                        and self.index.revision == self.shown_revision):
                    self._open(hit["files"][0]["path"])
                return
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))

    def _index_ready(self):
        result = self.index.take()
        if result is None:
            return
        self.shown_revision, groups, counts, sig, error = result
        if self.down and self.down[0][0] in ("file", "reveal"):
            self.down[1] = True
        v = self.view
        change = v.page != self.page
        if change:
            v.scroll = v.scroll_v = v.scroll_target = 0
            v.file_in.clear()
            v.anim.clear()
            v.expanded = None
            v.page = self.page
        v.empty_message = ("暂时无法读取桌面", "请检查访问权限，组件会自动重试") if error else None
        if not error and self.page == "search":
            v.empty_message = (("没有找到匹配项", "试试更短的关键词") if self.query.strip()
                               else ("搜索桌面", "输入名称或格式，按 Esc 返回分类"))
        v.counts = counts
        v.set_groups(groups, sig=sig)
        if self.page != "all" and not v.expanded and any(groups.values()):
            v.toggle(next(iter(groups)))
        if change:
            v.trigger_sweep()
        v.hover = None
        self._kick()

    def _manager(self):
        args = [sys.executable, os.path.join(BASE_DIR, "app.py"), "--data-dir", self.data_dir]
        if self.custom:
            args.extend(["--desktop", self.desktop])
        try:
            subprocess.Popen(args, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            user32.MessageBoxW(self.hwnd, str(exc), "无法启动整理中心", 0x10)

    def _background_changed(self):
        self.generation += 1
        self.cap_token += 1
        self.thread.accepted = None
        user32.KillTimer(self.hwnd, 3)
        if self.material == "live" and not self.hidden:
            user32.SetTimer(self.hwnd, 3, CAPTURE_MS, None)
        self.view.retire(self.view.backdrop)
        self.view.set_backdrop(None, 0)
        self._kick()

    # ------------------------------------------------------------ helpers
    def _open(self, path):
        try:
            os.startfile(path)
        except OSError as exc:
            user32.MessageBoxW(self.hwnd, str(exc), "无法打开此项目", 0x30)
            self._scan_now()

    def _reveal(self, path):
        try:
            subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)])
        except OSError as exc:
            user32.MessageBoxW(self.hwnd, str(exc), "无法定位此项目", 0x30)

    def _set_topmost(self, on):
        self.topmost = bool(on)
        self.view.topmost = self.topmost
        if self.hwnd:
            user32.SetWindowPos(self.hwnd, wt.HWND(HWND_TOPMOST if on else HWND_NOTOPMOST), 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        self._save_state()
        self._present()
        self._request_capture(force=True)

    def _close(self):
        self._end_search()
        self._save_state()
        hwnd, self.hwnd = self.hwnd, None
        if hwnd:
            user32.DestroyWindow(hwnd)

    def _toggle_visible(self):
        if self.hidden:
            self._summon()
        elif self.tray and self.tray.ready:
            self._end_search()
            self.hidden = True
            self.anim_on = False
            if self._hires and winmm:
                winmm.timeEndPeriod(1)
                self._hires = False
            self.view.clear_pointer()
            self.view.hover = None
            user32.KillTimer(self.hwnd, 3)
            user32.ShowWindow(self.hwnd, 0)
            self.view.release_frames()

    def _summon(self):
        """Launching again or clicking the tray icon reveals the existing window."""
        self.hidden = False
        if self.material == "live":
            user32.SetTimer(self.hwnd, 3, CAPTURE_MS, None)
        nx, ny = self.clamp_pos(self.x, self.y)
        if (nx, ny) != (self.x, self.y):
            self.x, self.y = nx, ny
            user32.SetWindowPos(self.hwnd, None, self.x, self.y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            self._save_state()
        self.view.max_card_h = self._max_card_h_for(self.y)
        self.view.clamp_scroll()
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        user32.SetWindowPos(self.hwnd, wt.HWND(HWND_TOPMOST if self.topmost else HWND_TOP), 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        self._present()
        self.view.prewarm()
        self._kick()
        self._request_capture(force=True)

    # ------------------------------------------------------------ input
    def _set_hover(self, hit):
        if hit != self.view.hover:
            self.view.hover = hit
            self._kick()

    def _on_mouse_move(self, lp):
        lx = _lo16(lp) / self.s
        ly = _hi16(lp) / self.s
        if not self.tracking:
            tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, self.hwnd, 0)
            self.tracking = bool(user32.TrackMouseEvent(ctypes.byref(tme)))
        if self.drag is not None:
            cur = POINT()
            user32.GetCursorPos(ctypes.byref(cur))
            nx, ny = self.clamp_pos(cur.x - self.drag[0], cur.y - self.drag[1])
            if nx != self.x or ny != self.y:
                self.x, self.y = int(nx), int(ny)
                user32.SetWindowPos(self.hwnd, None, self.x, self.y, 0, 0,
                                    SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            return
        if self.thumb_drag is not None:
            self._scrub(ly)
            return
        if self.view.set_pointer(lx, ly):
            self._kick()
        hit = self.view.hit(lx, ly)
        self._set_hover(hit)
        if self.down is not None and hit != self.down[0]:
            self.down[1] = True
            if self.view.pressed is not None:
                self.view.pressed = None
                self._kick()

    def _scrub(self, ly):
        top, travel, _, _ = self.view.scroll_metrics()
        if travel > 0:
            pos = clamp((ly - top - self.thumb_drag) / travel, 0, 1)
            self.view.scroll = self.view.scroll_target = self.view.layout.max_scroll() * pos
            self.view.scroll_v = 0.0
            self._kick()

    def _on_lbutton_down(self, lp):
        hit = self.view.hit(_lo16(lp) / self.s, _hi16(lp) / self.s)
        if hit is None:
            return
        if hit[0] == "scroll":
            ly = _hi16(lp) / self.s
            _, _, y, h = self.view.scroll_metrics()
            self.thumb_drag = ly - y if y <= ly <= y + h else h / 2
            user32.SetCapture(self.hwnd)
            self._scrub(ly)
            return
        if hit[0] == "header":
            cur = POINT()
            user32.GetCursorPos(ctypes.byref(cur))
            self.drag = [cur.x - self.x, cur.y - self.y]
            self.view.dragging = True
            self.view.clear_pointer()
            user32.SetCapture(self.hwnd)
            self._kick()
            return
        self.down = [hit, False]
        self.view.pressed = hit
        user32.SetCapture(self.hwnd)
        self._kick()

    def _on_lbutton_up(self, lp):
        if self.thumb_drag is not None:
            self.thumb_drag = None
            user32.ReleaseCapture()
            return
        if self.drag is not None:
            self.drag = None
            self.view.dragging = False
            user32.ReleaseCapture()
            self._settle_after_drag()
            return
        if self.down is None:
            return
        hit_dn, cancelled = self.down
        self.down = None
        self.view.pressed = None
        user32.ReleaseCapture()
        hit_up = self.view.hit(_lo16(lp) / self.s, _hi16(lp) / self.s)
        if not cancelled and hit_up == hit_dn:
            self._activate(hit_dn)
        self._kick()

    def _settle_after_drag(self):
        nx, ny = self.clamp_pos(self.x, self.y)
        if (nx, ny) != (self.x, self.y):
            self.x, self.y = nx, ny
            user32.SetWindowPos(self.hwnd, None, self.x, self.y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        self.view.max_card_h = self._max_card_h_for(self.y)
        self.view.clamp_scroll()
        self._save_state()
        self._present()
        self._kick()
        # the backdrop is re-captured when the lift spring ends (_on_anim), so the 19 ms screen
        # capture never overlaps the settle frames

    def _activate(self, hit):
        kind = hit[0]
        if kind == "btn":
            name = hit[1]
            if name == "close":
                self._close()
            elif name == "pin":
                self._set_topmost(not self.topmost)
            elif name == "search":
                if self.search:
                    self._end_search()
                else:
                    try:
                        self.search = SearchField(self)
                    except OSError as exc:
                        user32.MessageBoxW(self.hwnd, str(exc), "无法打开搜索框", 0x30)
                        return
                    self.view.searching = True
                    self.page = "search"
                    self._query_changed("")
                    self._kick()
            elif name == "manage":
                self._manager()
            elif name in ("all", "recent", "favorites"):
                if self.search:
                    self._end_search(name)
                    return
                if name != self.page:
                    self.page = name
                    self._scan_now()
                else:
                    self.view.scroll_target = 0
                    if name == "all" and self.view.expanded:
                        self.view.toggle(self.view.expanded)
                self._kick()
            elif name == "refresh":
                self._scan_now(refresh=True)
                self.generation += 1
                self.view.trigger_sweep()
                self._kick()
        elif kind == "row":
            self.view.toggle(hit[1])
            # the final-area capture is requested when the motion ends (_on_anim): requesting it
            # mid-flight made the worker's 19 ms screen capture compete with the render thread
            # and drop a frame whenever the spring lingered on one height for two frames
            self._kick()
        elif kind == "file":
            it = self.view.layout.item(hit[1])
            if it is not None and 0 <= hit[2] < len(it["files"]):
                self._open(it["files"][hit[2]]["path"])
        elif kind == "reveal":
            it = self.view.layout.item(hit[1])
            if it is not None and 0 <= hit[2] < len(it["files"]):
                self._reveal(it["files"][hit[2]]["path"])

    def _on_wheel(self, wp):
        delta = _hi16(wp)
        if not delta:
            return
        self.view.scroll_target = clamp(self.view.scroll_target - (delta / 120.0) * 68.0,
                                        0.0, self.view._final_max_scroll())
        self._kick()


    # ------------------------------------------------------------ context menu
    def _menu(self, lp):
        hit = self.view.hit(_lo16(lp) / self.s, _hi16(lp) / self.s) if lp is not None else None
        path = None
        if hit and hit[0] in ("file", "reveal"):
            path = self.view.layout.item(hit[1])["files"][hit[2]]["path"]
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return

        def add(cmd=0, text=None, checked=False):
            style = (MF_CHECKED if checked else MF_STRING) if cmd else MF_SEPARATOR
            user32.AppendMenuW(hmenu, style, cmd, text)

        if path:
            add(11, "取消收藏" if path in self.favorites else "加入收藏")
            add(12, "打开所在位置")
            add(13, "复制完整路径")
            add()
        if self.tray and self.tray.ready:
            add(7, "显示组件" if self.hidden else "隐藏到托盘")
        add(5, "打开整理中心")
        add(3, "打开桌面文件夹")
        add(1, "刷新分类")
        add()
        orders = ("name", "mtime", "size")
        for i, text in enumerate(("按名称排序", "最近修改优先", "大文件优先")):
            add(20 + i, text, self.order == orders[i])
        add()
        modes = ("wallpaper", "live", "plain")
        for i, text in enumerate(("壁纸玻璃", "窗口背景（定时截取组件后方）", "纯色背景")):
            add(30 + i, text, self.material == modes[i])
        add()
        themes = (None, "light", "dark")
        for i, text in enumerate(("自动配色", "浅色", "深色")):
            add(40 + i, text, self.view.force_theme == themes[i])
        add(6, "减少动态效果", self.view.reduced)
        add(8, "紧凑布局", self.compact)
        add(2, "置顶显示", self.topmost)
        add()
        add(4, "关闭组件")
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        self.menu_open = True
        try:
            user32.SetForegroundWindow(self.hwnd)
            cmd = user32.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
        finally:
            self.menu_open = False
            user32.DestroyMenu(hmenu)
        if not self.hwnd:
            return
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        if cmd == 1:
            self._activate(("btn", "refresh"))
        elif cmd == 2:
            self._set_topmost(not self.topmost)
        elif cmd == 3:
            self._open(self.desktop)
        elif cmd == 4:
            self._close()
            return
        elif cmd == 5:
            self._manager()
        elif cmd == 7:
            self._toggle_visible()
        elif cmd == 6:
            self.view.reduced = not self.view.reduced
        elif cmd == 8:
            self._toggle_compact()
        elif cmd == 11 and path:
            self.favorites.symmetric_difference_update([path])
            self._scan_now()
        elif cmd == 12 and path:
            self._reveal(path)
        elif cmd == 13 and path:
            copy_path(self.hwnd, path)
        elif 20 <= cmd <= 22:
            self.order = orders[cmd - 20]
            self.view.scroll_target = 0
            self._scan_now()
        elif 30 <= cmd <= 32:
            self.material = modes[cmd - 30]
            self._background_changed()
        elif 40 <= cmd <= 42:
            self.view.force_theme = themes[cmd - 40]
        if cmd:
            self._save_state()
            self._kick()

    # ------------------------------------------------------------ window proc
    def _wndproc(self, hwnd, msg, wp, lp):
        try:
            if msg == WM_APP_SEARCH_CLOSE:
                self._end_search()
                return 0
            if msg == 0x0003 and self.search:  # WM_MOVE
                self.search.move()
            if msg == WM_APP_TRAY:
                if lp == WM_LBUTTONUP:
                    self._toggle_visible()
                elif lp == WM_RBUTTONUP:
                    self._menu(None)
                return 0
            if msg == win_shell.TASKBAR_CREATED and self.tray:
                self.tray.add()
                if self.hidden and not self.tray.ready:
                    self._summon()
                return 0
            if msg == WM_TIMER:
                if wp == 3 and self.material == "live":
                    self._request_capture()
                return 0
            if msg == WM_APP_INDEX:
                self._index_ready()
                return 0
            if msg in (WM_SETTINGCHANGE, WM_DISPLAYCHANGE) and self.hwnd:
                if not self.hidden and (msg == WM_DISPLAYCHANGE or wp == 0x002F):
                    self._summon()
                if msg == WM_DISPLAYCHANGE or wp == 0x0014:
                    self._background_changed()
                return 0
            if msg == WM_APP_BACKDROP:
                self._on_backdrop()
                return 0
            if msg == WM_APP_SUMMON:
                self._summon()
                return 0
            if msg == WM_MOUSEMOVE:
                self._on_mouse_move(lp)
                return 0
            if msg == WM_MOUSELEAVE:
                self.tracking = False
                if self.view.clear_pointer():
                    self._kick()
                if self.drag is None and self.down is None:
                    self._set_hover(None)
                return 0
            if msg == WM_LBUTTONDOWN:
                self._on_lbutton_down(lp)
                return 0
            if msg == WM_LBUTTONUP:
                self._on_lbutton_up(lp)
                return 0
            if msg == WM_RBUTTONUP:
                self._menu(lp)
                return 0
            if msg == WM_MOUSEWHEEL:
                self._on_wheel(wp)
                return 0
            if msg == WM_CAPTURECHANGED:
                self.thumb_drag = None
                was_drag = self.view.dragging
                self.drag = None
                self.down = None
                self.view.dragging = False
                if self.view.pressed is not None:
                    self.view.pressed = None
                    self._kick()
                elif was_drag:
                    self._kick()
                return 0
            if msg == WM_SETCURSOR:
                hit = self.view.hover
                hand = hit is not None and hit[0] in ("btn", "row", "file", "reveal", "scroll")
                user32.SetCursor(self._hand if hand else self._arrow)
                return 1
            if msg == WM_CLOSE:
                self._close()
                return 0
            if msg == WM_QUERYENDSESSION:
                return 1
            if msg == WM_ENDSESSION:
                if wp:
                    self._save_state()
                return 0
            if msg == WM_PAINT:
                ps = ctypes.create_string_buffer(128)
                hdc = user32.BeginPaint(hwnd, ps)
                if hdc:
                    user32.EndPaint(hwnd, ps)
                return 0
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_DESTROY:
                if self.tray:
                    self.tray.remove()
                    self.tray = None
                for tid in (1, 2, 3):
                    user32.KillTimer(hwnd, tid)
                if self._hires and winmm is not None:
                    winmm.timeEndPeriod(1)
                    self._hires = False
                self.anim_on = False
                self._save_state()
                self.thread.stop()
                self.index.stop()
                self.view.flush_trash()
                self.hwnd = None
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            _log("wndproc: " + traceback.format_exc())
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    # ------------------------------------------------------------ run
    def run(self):
        _log("start: s=%.2f pos=(%d,%d) topmost=%s" % (self.s, self.x, self.y, self.topmost))
        self._scan_now()
        self.index.start()
        icon = app_icon()
        handle = wt.HICON()
        if _g.GdipCreateHICONFromBitmap(icon.bmp, ctypes.byref(handle)) == 0:
            self.tray = win_shell.Tray(self.hwnd, WM_APP_TRAY, handle)
        icon.dispose()
        self._present()
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        self.view.prewarm()
        if self.material == "live":
            user32.SetTimer(self.hwnd, 3, CAPTURE_MS, None)
        self._request_capture(force=True)
        msg = MSG()
        # Animation runs on this thread as a vsync-paced loop: sleep until the next composition
        # frame, drain whatever input queued up, then advance the springs and present one frame.
        # (WM_TIMER ticks can never hold a steady 60 fps: 16 ms timers snap to the 15.6 ms tick
        # and alternate 16/31 ms, so the old timer-driven animation stuttered.)
        PM_REMOVE = 1
        while True:
            if self.anim_on and self.hwnd:
                self._wait_frame()
                drained = 0
                quit = False
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_QUIT:
                        quit = True
                        break
                    self._dispatch(msg)
                    drained += 1
                    if not self.hwnd or drained > 64:
                        break
                if quit or not self.hwnd:
                    break
                if self.anim_on:
                    self._on_anim()
                continue
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            self._dispatch(msg)
        self.thread.stop()
        self.index.stop()
        self.thread.join(.5)
        self.index.join(.5)
        try:
            self.view.release_frames()
            if self.view.backdrop:
                self.view.backdrop.dispose()
                self.view.backdrop = None
            if self._screen_dc:
                user32.ReleaseDC(None, self._screen_dc)
                self._screen_dc = None
        except Exception:
            pass
        return 0


# ================================================================ entry / preview

def get_scale():
    try:
        dpi = user32.GetDpiForSystem()
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    try:
        hdc = user32.GetDC(None)
        dpi = gdi32.GetDeviceCaps(hdc, 88)
        user32.ReleaseDC(None, hdc)
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _preview(args):
    """Offscreen render for design iteration (wallpaper crop as a fake desktop)."""
    s = float(args.scale) if args.scale else 1.0
    desktop = os.path.abspath(args.desktop) if args.desktop else core.shell_folder(core.CSIDL_DESKTOP)
    groups = scan_desktop(desktop)
    view = View(groups, s, width=max(320, args.width), topmost=True)
    if args.expanded:
        key = args.expanded
        if key == "auto":
            key = view.layout.items[0]["key"] if view.layout.items else None
        if key:
            p = clamp(args.progress, 0.0, 1.0)
            view.expanded = key
            view.anim[key] = {"p": p, "v": 0.0, "target": 1.0, "k": SPR_EXPAND[0], "c": SPR_EXPAND[1]}
            view._update_layout()
            if args.scroll:
                view.scroll = view.scroll_target = clamp(args.scroll, 0.0, view.layout.max_scroll())
    if args.light:
        view.force_theme = "light"
    elif args.dark:
        view.force_theme = "dark"
    out = view.render()
    w, h = view.out_w, view.out_h
    bg = args.scene_bg
    if not bg:
        bg = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Themes", "TranscodedWallpaper")
    scene = None
    if bg and os.path.isfile(bg) and bg.lower().endswith((".jpg", ".jpeg", ".png", ".bmp", ".webp")):
        bmp = VP()
        if _g.GdipCreateBitmapFromFile(bg, ctypes.byref(bmp)) == 0:
            iw, ih = ctypes.c_uint(), ctypes.c_uint()
            _g.GdipGetImageWidth(bmp, ctypes.byref(iw))
            _g.GdipGetImageHeight(bmp, ctypes.byref(ih))
            scene = Canvas(w, h)
            g = scene.graphics()
            _g.GdipGraphicsClear(g, 0xFF000000)
            _g.GdipSetInterpolationMode(g, 7)
            _g.GdipSetPixelOffsetMode(g, 2)
            _g.GdipSetCompositingQuality(g, 2)
            scale = max(w / float(iw.value), h / float(ih.value))
            sw, sh = w / scale, h / scale
            sx = clamp(iw.value * args.fx - sw / 2.0, 0.0, iw.value - sw)
            sy = clamp(ih.value * args.fy - sh / 2.0, 0.0, ih.value - sh)
            _g.GdipDrawImageRectRect(g, bmp, 0, 0, w, h, sx, sy, sw, sh, UNIT_PIXEL, None, None, None)
            _g.GdipDisposeImage(bmp)
    if scene is None:
        scene = Canvas(w, h)
        g = scene.graphics()
        _g.GdipGraphicsClear(g, 0xFF2B4A78 if not args.light else 0xFFE9EDF2)
    blurred = blur_canvas(scene, w, h, sat=0.88)
    lum = luminance_of(blurred)
    view.set_backdrop(blurred, lum, (0, 0))
    out = view.render()
    fw, fh = view.out_w, view.out_h
    if (fw, fh) != (w, h):
        scene2 = Canvas(fw, fh)
        g = scene2.graphics()
        _g.GdipSetInterpolationMode(g, 7)
        _g.GdipSetPixelOffsetMode(g, 2)
        _g.GdipSetCompositingQuality(g, 2)
        _g.GdipDrawImageRectRect(g, scene.bmp, 0, 0, fw, fh, 0, 0, w, h, UNIT_PIXEL, None, None, None)
        scene = scene2
        w, h = fw, fh
    final = Canvas(fw, fh)
    g = final.graphics()
    _g.GdipGraphicsClear(g, 0xFF000000)
    _g.GdipDrawImageRectRect(g, scene.bmp, 0, 0, fw, fh, 0, 0, w, h, UNIT_PIXEL, None, None, None)
    _g.GdipDrawImageRectRect(g, out.bmp, 0, 0, fw, fh, 0, 0, fw, fh, UNIT_PIXEL, None, None, None)
    rc = save_png(final, os.path.abspath(args.preview))
    print("preview: %s %dx%d lum=%.2f save_rc=%s" % (args.preview, w, h, lum, rc))
    return 0


def window_class(custom):
    return "DesktopTidyGlassWidget" + ("-" + core.profile_key(custom) if custom else "")


def main():
    parser = argparse.ArgumentParser(description="Desktop Tidy Widget - liquid glass")
    parser.add_argument("--desktop", default="")
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--width", type=int, default=CARD_W_DEFAULT)
    parser.add_argument("--preview", default="", help=argparse.SUPPRESS)
    parser.add_argument("--expanded", default="", help=argparse.SUPPRESS)
    parser.add_argument("--progress", type=float, default=1.0, help=argparse.SUPPRESS)
    parser.add_argument("--scroll", type=float, default=0.0, help=argparse.SUPPRESS)
    parser.add_argument("--scale", type=float, default=0.0, help=argparse.SUPPRESS)
    parser.add_argument("--fx", type=float, default=0.74, help=argparse.SUPPRESS)
    parser.add_argument("--fy", type=float, default=0.22, help=argparse.SUPPRESS)
    parser.add_argument("--scene-bg", default="", help=argparse.SUPPRESS)
    parser.add_argument("--light", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dark", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if os.name != "nt":
        print("Desktop Tidy currently supports Windows only.")
        return 1
    user32.SetProcessDPIAware()
    gdiplus_start()
    if args.preview:
        return _preview(args)

    name = window_class(args.desktop)
    mutex = kernel32.CreateMutexW(None, False, "Local\\" + name)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        # Already running: bring that window back on-screen instead of silently exiting.
        for _ in range(20):
            hwnd = user32.FindWindowW(name, None)
            if hwnd:
                user32.PostMessageW(hwnd, WM_APP_SUMMON, 0, 0)
                break
            time.sleep(0.05)
        return 0

    desktop = os.path.abspath(args.desktop) if args.desktop else core.shell_folder(core.CSIDL_DESKTOP)
    if not desktop or not os.path.isdir(desktop):
        raise SystemExit("找不到桌面文件夹")
    data_dir = os.path.abspath(args.data_dir) if args.data_dir else core.default_data_dir(args.desktop)
    os.makedirs(data_dir, exist_ok=True)
    global _DATA_DIR
    _DATA_DIR = data_dir
    widget = Widget(desktop, data_dir, width=clamp(args.width, 320, 760), custom=bool(args.desktop))
    def _excepthook(et, ev, tb):
        _log("fatal: " + "".join(traceback.format_exception(et, ev, tb)))
    sys.excepthook = _excepthook
    try:
        import gc
        gc.collect()
        gc.freeze()   # startup objects move to a permanent generation: no gen-2 passes mid-animation
    except Exception:
        pass
    try:
        widget._place_initial(widget._load_state())
        widget._create_window()
        widget.thread.start()
        return widget.run()
    except Exception:
        _log("fatal: " + traceback.format_exc())
        raise


_DATA_DIR = ""


def _log(msg):
    try:
        if not _DATA_DIR:
            return
        path = os.path.join(_DATA_DIR, "widget.log")
        if os.path.isfile(path) and os.path.getsize(path) > 256 * 1024:
            os.remove(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
