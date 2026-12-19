#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Desktop Tidy - a lightweight Windows desktop file organizer.

Pure Python standard library. Starts a local-only web UI and opens it in the
default browser. No files are touched until the user confirms an action.
"""

import argparse
import base64
import ctypes
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
import zipfile
import zlib
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import transfers
from catalog import (CSIDL_DESKTOP, CSIDL_COMMON_DESKTOPDIRECTORY, FILE_ATTRIBUTE_HIDDEN,
                     FILE_ATTRIBUTE_SYSTEM, IGNORED_NAMES, CLOUD_ONLY, IN_PROGRESS,
                     DETAIL_NAMES, broad, classify, shell_folder, rule_map, profile_key, default_data_dir)

APP_ID = "desktop-tidy"
VERSION = "2.0.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")

CATEGORY_NAMES = list(dict.fromkeys(broad(key) for key in DETAIL_NAMES))
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff"}
THUMB_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico"}

# Semantic (purpose-based) categories. Files are grouped by what they are for,
# using the file name plus text extracted from common document formats.
SEMANTIC_NAMES = [
    "发票票据", "合同协议", "证件材料", "简历求职", "学习课件", "备考复习",
    "论文文献", "报告总结", "会议记录", "财务报销", "说明手册",
    "截图录屏", "照片影像", "图片素材", "视频影片", "音乐音频", "电子书",
    "安装软件", "代码开发", "压缩归档", "未分类",
]
SEMANTIC_FALLBACK = "未分类"
SEMANTIC_MIN_SCORE = 2.0
SEMANTIC_CACHE = {}
SEMANTIC_CACHE_LIMIT = 3000

DEFAULT_SETTINGS = {"target": "", "include_public": False, "recent_destinations": []}
ACTION_LOCK = threading.RLock()
SEMANTIC_LOCK = threading.Lock()
ANALYSIS_SLOT = threading.Lock()


class TaskProgress:
    """A client token follows one in-flight request. Cancellation is between items."""
    active = {}
    lock = threading.Lock()

    def __init__(self, token):
        if token is not None and (not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token)):
            raise ValueError("无效的任务编号")
        self.token = token
        self.cancel = threading.Event()
        self.stopped = False
        self.current = {"index": 0, "total": 0, "name": ""}
        self.copied = []

    def __enter__(self):
        if self.token:
            with self.lock:
                if self.token in self.active:
                    raise ValueError("这项操作正在执行")
                self.active[self.token] = self
        return self

    def __exit__(self, *exc):
        with self.lock:
            self.active.pop(self.token, None)

    @classmethod
    def status(cls, token, cancel=False):
        with cls.lock:
            job = cls.active.get(token) if isinstance(token, str) else None
            if not job:
                return None
            if cancel:
                job.cancel.set()
            return dict(job.current, stopping=job.cancel.is_set())

    def begin(self, index, total, name):
        if self.cancel.is_set():
            self.stopped = True
            return False
        # Publish a complete, immutable snapshot without per-file polling or timers.
        self.current = {"index": index, "total": total, "name": name}
        return True

DATA_DIR = ""
SETTINGS_FILE = ""
HISTORY_FILE = ""
LOG_FILE = ""
USER_DESKTOP = ""
PUBLIC_DESKTOP = ""


# ---------------------------------------------------------------- utilities

def log(message):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    try:
        if sys.stderr:
            print(line, file=sys.stderr, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def same_path(a, b):
    return norm(a) == norm(b)


def is_within(child, parent):
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except (ValueError, OSError):
        return False


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_settings():
    data = DEFAULT_SETTINGS.copy()
    loaded = load_json(SETTINGS_FILE, {})
    if isinstance(loaded, dict):
        data.update(loaded)
    data["include_public"] = bool(data.get("include_public"))
    data["rules"] = rule_map(data.get("rules"))
    rec = data.get("recent_destinations")
    data["recent_destinations"] = [p for p in rec if isinstance(p, str)][:5] if isinstance(rec, list) else []
    return data


def save_settings(settings):
    save_json(SETTINGS_FILE, settings)


def default_target():
    return os.path.join(USER_DESKTOP, "整理箱")


def resolved_target(settings):
    raw = (settings.get("target") or "").strip()
    if not raw:
        return default_target()
    raw = os.path.expandvars(os.path.expanduser(raw))
    if not os.path.isabs(raw):
        raw = os.path.join(USER_DESKTOP, raw)
    return os.path.abspath(raw)


def desktop_roots(settings):
    roots = [USER_DESKTOP]
    if settings.get("include_public") and PUBLIC_DESKTOP:
        roots.append(PUBLIC_DESKTOP)
    out, seen = [], set()
    for root in roots:
        if root and os.path.isdir(root) and norm(root) not in seen:
            seen.add(norm(root))
            out.append(root)
    return out


def unique_path(path, is_dir=False):
    if not os.path.lexists(path):
        return path
    base, ext = (path, "") if is_dir else os.path.splitext(path)
    index = 1
    while os.path.lexists("%s (%d)%s" % (base, index, ext)):
        index += 1
    return "%s (%d)%s" % (base, index, ext)


def count_items(path, limit=500):
    total = 0
    try:
        with os.scandir(path) as it:
            for _ in it:
                total += 1
                if total >= limit:
                    break
    except OSError:
        pass
    return total


def categorize(path):
    return broad(classify(path, os.path.splitext(path)[1].lower().lstrip(".")))


def fmt_size(num):
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return "%.1f %s" % (num, unit) if unit != "B" else "%d B" % num
        num /= 1024.0
    return "%d B" % num


# ------------------------------------------------------- semantic classification

TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".tsv", ".log", ".json", ".xml",
             ".html", ".htm", ".rtf", ".ini", ".cfg", ".conf", ".yaml", ".yml",
             ".srt", ".ass", ".nfo", ".tex", ".rst", ".adoc"}
OOXML_DOC_EXTS = {".docx", ".docm", ".dotx"}
OOXML_SHEET_EXTS = {".xlsx", ".xlsm", ".xltx"}
OOXML_SLIDE_EXTS = {".pptx", ".pptm", ".potx"}
LEGACY_DOC_EXTS = {".doc", ".xls", ".ppt", ".wps", ".et", ".dps"}
ODF_EXTS = {".odt", ".ods", ".odp", ".ott", ".ots", ".otp"}
OFD_EXTS = {".ofd"}
XMIND_EXTS = {".xmind"}
TEXT_LIMIT = 60000


def _decode_bytes(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16", "ignore")
        except Exception:
            return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "ignore")
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", "ignore")


def _clean_text(text, limit=TEXT_LIMIT):
    text = (text or "").replace("\x00", " ").replace("\ufeff", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _strip_markup(text, ext):
    if ext in (".html", ".htm", ".xml"):
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        return html.unescape(text)
    if ext == ".rtf":
        text = re.sub(r"\\'([0-9a-fA-F]{2})", " ", text)
        text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
        return text.replace("{", " ").replace("}", " ")
    return text


def _read_plain(path, ext, limit=TEXT_LIMIT):
    with open(path, "rb") as fh:
        raw = fh.read(min(limit * 4, 12 * 1024 * 1024))
    if b"\x00" in raw[:2048] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return ""
    return _clean_text(_strip_markup(_decode_bytes(raw), ext), limit)


def _xml_collect(data, locals_wanted, out, chars_left, attr_locals=None):
    try:
        root = ET.fromstring(data)
    except Exception:
        return
    for el in root.iter():
        tag = el.tag
        if not isinstance(tag, str):
            continue
        local = tag.rsplit("}", 1)[-1]
        if local in locals_wanted and el.text:
            piece = el.text.strip()
            if piece:
                out.append(piece)
                chars_left[0] -= len(piece)
                if chars_left[0] <= 0:
                    return
        if attr_locals and local in attr_locals:
            for key in attr_locals[local]:
                val = el.attrib.get(key)
                if val:
                    out.append(val)
                    chars_left[0] -= len(val)


def _ooxml_extract(path, kind):
    """Extract visible text from docx / xlsx / pptx zip packages."""
    picked = []
    try:
        with zipfile.ZipFile(path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            by_name = {i.filename: i for i in infos}

            def add(name, mode):
                info = by_name.get(name)
                if info is not None:
                    picked.append((info, mode))

            if kind == "doc":
                add("word/document.xml", "text")
                for name in sorted(by_name):
                    if re.match(r"word/(header|footer|footnotes|endnotes)\d*\.xml$", name):
                        add(name, "text")
            elif kind == "sheet":
                add("xl/sharedStrings.xml", "text")
                add("xl/workbook.xml", "attr")
                for name in sorted(by_name):
                    if re.match(r"xl/worksheets/sheet\d+\.xml$", name):
                        add(name, "values")
            else:
                slides = sorted((n for n in by_name if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                                key=lambda n: int(re.findall(r"\d+", n)[-1]))
                notes = sorted((n for n in by_name if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)),
                               key=lambda n: int(re.findall(r"\d+", n)[-1]))
                for name in slides + notes:
                    add(name, "text")
            out, chars_left, budget = [], [TEXT_LIMIT], [12 * 1024 * 1024]
            for info, mode in picked[:40]:
                if budget[0] <= 0 or chars_left[0] <= 0:
                    break
                if info.file_size > 4 * 1024 * 1024:
                    continue
                with zf.open(info) as fh:
                    data = fh.read(min(budget[0], 4 * 1024 * 1024))
                budget[0] -= len(data)
                if mode == "text":
                    _xml_collect(data, ("t",), out, chars_left)
                elif mode == "attr":
                    _xml_collect(data, (), out, chars_left, {"sheet": ["name"]})
                else:
                    _xml_collect(data, ("t", "v"), out, chars_left)
            return _clean_text(" ".join(out))
    except Exception:
        return ""


def _epub_extract(path):
    out, chars_left, budget = [], [TEXT_LIMIT], [12 * 1024 * 1024]
    try:
        with zipfile.ZipFile(path) as zf:
            names = [i.filename for i in zf.infolist()
                     if i.filename.lower().endswith((".xhtml", ".html", ".htm")) and not i.is_dir()]
            for name in sorted(names)[:30]:
                if budget[0] <= 0 or chars_left[0] <= 0:
                    break
                info = zf.getinfo(name)
                if info.file_size > 2 * 1024 * 1024:
                    continue
                with zf.open(info) as fh:
                    data = fh.read(min(budget[0], 2 * 1024 * 1024))
                budget[0] -= len(data)
                text = _strip_markup(_decode_bytes(data), ".html")
                text = _clean_text(text, chars_left[0])
                if text:
                    out.append(text)
                    chars_left[0] -= len(text)
        return _clean_text(" ".join(out))
    except Exception:
        return ""


def _legacy_office_extract(path):
    """Rough UTF-16 text run scan for old binary .doc/.xls/.ppt files."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(4 * 1024 * 1024)
    except OSError:
        return ""
    text = raw.decode("utf-16-le", "ignore")
    runs = re.findall(r"[\u4e00-\u9fffA-Za-z0-9，。、；：！？（）《》“”‘’%．.·\-]{4,}", text)
    good = [r for r in runs if len(r) >= 6 or len(re.findall(r"[\u4e00-\u9fff]", r)) >= 2]
    return _clean_text(" ".join(good))


def _looks_like_text(raw):
    if not raw or b"\x00" in raw[:1024]:
        return False
    if raw.startswith((b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf")):
        return True
    sample = raw[:2048]
    good = sum(1 for b in sample if b in (9, 10, 13) or 32 <= b < 127 or b >= 128)
    return good / float(len(sample)) > 0.9


def _pdf_unescape(raw):
    out, i, n = bytearray(), 0, len(raw)
    escapes = {110: 10, 114: 13, 116: 9, 98: 8, 102: 12, 40: 40, 41: 41, 92: 92}
    while i < n:
        c = raw[i]
        if c != 92:
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        e = raw[i]
        if e in escapes:
            out.append(escapes[e])
            i += 1
        elif 48 <= e <= 55:
            digits = bytes([e])
            i += 1
            for _ in range(2):
                if i < n and 48 <= raw[i] <= 55:
                    digits += bytes([raw[i]])
                    i += 1
                else:
                    break
            out.append(int(digits, 8) & 0xFF)
        elif e in (10, 13):
            i += 1
            if e == 13 and i < n and raw[i] == 10:
                i += 1
        else:
            out.append(e)
            i += 1
    return bytes(out)


def _parse_pdf_cmap(text, cmap):
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            try:
                raw = bytes.fromhex(dst if len(dst) % 2 == 0 else "0" + dst)
                cmap[(max(1, len(src) // 2), int(src, 16))] = raw.decode("utf-16-be", "ignore")
            except Exception:
                pass
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            try:
                width = max(1, len(lo) // 2)
                lo_i, hi_i, dst_i = int(lo, 16), int(hi, 16), int(dst, 16)
                hi_i = min(hi_i, lo_i + 1024)
                raw = bytes.fromhex(dst if len(dst) % 2 == 0 else "0" + dst)
                base = raw.decode("utf-16-be", "ignore")
                if len(base) != 1:
                    cmap[(width, lo_i)] = base
                    continue
                for code in range(lo_i, hi_i + 1):
                    cmap[(width, code)] = chr(ord(base) + code - lo_i)
            except Exception:
                pass


def _pdf_decode_hex(hexstr, cmap):
    try:
        data = bytes.fromhex(hexstr)
    except ValueError:
        return ""
    if not data:
        return ""
    widths = sorted({w for (w, _) in cmap}, reverse=True)
    if widths:
        out, i, hits = [], 0, 0
        while i < len(data):
            matched = False
            for w in widths:
                if i + w <= len(data):
                    key = (w, int.from_bytes(data[i:i + w], "big"))
                    if key in cmap:
                        out.append(cmap[key])
                        i += w
                        hits += 1
                        matched = True
                        break
            if not matched:
                i += 1
        if hits:
            return "".join(out)
    if data.startswith((b"\xfe\xff", b"\xff\xfe")):
        return data.decode("utf-16", "ignore")
    if len(data) % 2 == 0:
        try:
            cand = data.decode("utf-16-be")
            if any("\u4e00" <= ch <= "\u9fff" for ch in cand) or (
                    all(ch.isprintable() for ch in cand) and sum(ch.isalnum() for ch in cand) >= len(cand) / 2):
                return cand
        except UnicodeDecodeError:
            pass
    return _decode_bytes(data)


_PDF_TOKEN = re.compile(
    rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>|\[|\]|/[A-Za-z0-9+._#-]+|[-+]?\d*\.?\d+|[A-Za-z'\"*]+", re.S)
_PDF_KERN_SPACE = 150.0  # TJ 字距数组里小于此值的间隙视为单词间空格


def _pdf_stream_text(data, cmap, cmaps=None):
    """Extract text from one decoded content stream.

    cmaps maps a Tf font resource name (bytes, e.g. b"F2+0") to its own
    ToUnicode table. Per-font tables are required: subset fonts (Chrome/Skia,
    Word) remap printable code points to arbitrary glyphs, so merging every
    font's table would decode into garbage.
    """
    if b"BT" not in data:
        return ""
    fonts = cmaps or {}
    out = []

    def decode_raw(raw, font):
        table = fonts.get(font)
        if table:
            return "".join(table.get((1, ch), chr(ch)) for ch in raw)
        if raw.startswith((b"\xfe\xff", b"\xff\xfe")):
            return raw.decode("utf-16", "ignore")
        return _decode_bytes(raw)

    def decode_hex(raw, font):
        hexstr = re.sub(rb"\s+", b"", raw).decode("ascii", "ignore")
        table = fonts.get(font)
        if table:
            try:
                bs = bytes.fromhex(hexstr)
            except ValueError:
                return ""
            chars, i = [], 0
            while i < len(bs):
                one = table.get((1, bs[i]))
                if one is not None:
                    chars.append(one)
                    i += 1
                elif i + 1 < len(bs) and (2, int.from_bytes(bs[i:i + 2], "big")) in table:
                    chars.append(table[(2, int.from_bytes(bs[i:i + 2], "big"))])
                    i += 2
                else:
                    i += 1
            return "".join(chars)
        return _pdf_decode_hex(hexstr, cmap)

    for block in re.findall(rb"BT(.*?)ET", data, re.S):
        parts = []
        cur_font = None
        operands = []
        array_items = None
        for m in _PDF_TOKEN.finditer(block):
            tok = m.group(0)
            if tok == b"[":
                array_items = []
                continue
            if tok == b"]":
                operands.append(("array", array_items or []))
                array_items = None
                continue
            if tok.startswith(b"(") or tok.startswith(b"<"):
                item = ("hex", tok[1:-1]) if tok.startswith(b"<") else ("str", _pdf_unescape(tok[1:-1]))
                if array_items is not None:
                    array_items.append(item)
                else:
                    operands.append(item)
                continue
            if array_items is not None:
                try:
                    array_items.append(("kern", float(tok)))
                except ValueError:
                    pass
                continue
            if tok.startswith(b"/"):
                operands.append(("name", tok[1:]))
                continue
            if tok == b"Tf":
                for kind, val in operands:
                    if kind == "name":
                        cur_font = val
                operands = []
                continue
            if tok in (b"Tj", b"TJ", b"'", b"\""):
                if tok in (b"'", b"\""):
                    parts.append(" ")
                for kind, val in operands:
                    if kind == "str":
                        parts.append(decode_raw(val, cur_font))
                    elif kind == "hex":
                        parts.append(decode_hex(val, cur_font))
                    elif kind == "array":
                        for k2, v2 in val:
                            if k2 == "kern":
                                if v2 <= -_PDF_KERN_SPACE:
                                    parts.append(" ")
                            elif k2 == "str":
                                parts.append(decode_raw(v2, cur_font))
                            elif k2 == "hex":
                                parts.append(decode_hex(v2, cur_font))
                operands = []
                continue
            if tok in (b"Td", b"TD", b"T*", b"Tm"):
                parts.append(" ")
                operands = []
                continue
            if tok[:1].isdigit() or tok[:1] in b"+-.":
                operands.append(("num", tok))
                continue
            operands = []
        piece = _clean_text("".join(parts), 8000)
        if piece:
            out.append(piece)
    return " ".join(out)


def _pdf_decode_stream(head, raw):
    """Decode one stream payload honoring its /Filter chain (ASCII85, Flate, RunLength)."""
    filters = []
    fm = re.search(rb"/Filter\s*(\[[^\]]*\]|/[A-Za-z0-9]+)", head)
    if fm:
        filters = re.findall(rb"/([A-Za-z0-9]+)", fm.group(1))
    elif b"FlateDecode" in head:
        filters = [b"FlateDecode"]
    data = raw
    for flt in filters:
        if flt == b"ASCII85Decode":
            body = data
            end = body.find(b"~>")
            if end >= 0:
                body = body[:end]
            try:
                data = base64.a85decode(body, adobe=False, ignorechars=b" \t\r\n\v\f")
            except Exception:
                try:
                    data = base64.a85decode(body + b"~>", adobe=True)
                except Exception:
                    return None
        elif flt == b"ASCIIHexDecode":
            body = re.sub(rb"\s+", b"", data)
            end = body.find(b">")
            if end >= 0:
                body = body[:end]
            if len(body) % 2:
                body += b"0"
            try:
                data = bytes.fromhex(body.decode("ascii", "ignore"))
            except Exception:
                return None
        elif flt == b"RunLengthDecode":
            out, i = bytearray(), 0
            while i < len(data):
                n = data[i]
                i += 1
                if n == 128:
                    break
                if n < 128:
                    out += data[i:i + n + 1]
                    i += n + 1
                elif i < len(data):
                    out += bytes([data[i]]) * (257 - n)
                    i += 1
            data = bytes(out)
        elif flt == b"FlateDecode":
            try:
                data = zlib.decompressobj().decompress(data, 4 * 1024 * 1024)
            except Exception:
                return None
        elif flt in (b"DCTDecode", b"JPXDecode", b"JBIG2Decode", b"CCITTFaxDecode"):
            return None
        else:
            return data
    return data


def _pdf_extract(path):
    try:
        with open(path, "rb") as fh:
            blob = fh.read(12 * 1024 * 1024)
    except OSError:
        return ""
    if b"%PDF" not in blob[:1024]:
        return ""
    streams, budget = [], [32 * 1024 * 1024]
    for m in re.finditer(rb"(?<!end)stream(?:\r\n|\n|\r)", blob):
        if len(streams) >= 240 or budget[0] <= 0:
            break
        start = m.end()
        end = blob.find(b"endstream", start)
        if end < 0:
            break
        raw = blob[start:end].rstrip(b"\r\n")
        if not raw or len(raw) > 4 * 1024 * 1024:
            continue
        head = blob[max(0, m.start() - 1600):m.start()]
        data = _pdf_decode_stream(head, raw)
        if data is None:
            continue
        budget[0] -= len(data)
        streams.append((head, data))

    # --- per-font ToUnicode tables -------------------------------------
    # Subset fonts (Chrome/Skia, Word, WPS) each carry their own ToUnicode
    # CMap that remaps low code points to arbitrary glyphs. Merging every
    # font's CMap into one table decodes text into garbage, so pair each
    # content-stream font resource (/F2+0 Tf) with its own CMap through the
    # PDF object graph.
    decoded = {}
    for head, data in streams:
        objs = list(re.finditer(rb"(\d+)\s+0\s+obj\b", head))
        if objs:
            decoded[int(objs[-1].group(1))] = data

    def _obj_dicts():
        for m in re.finditer(rb"(\d+)\s+0\s+obj\b(.*?)(?:\bendobj\b|\bstream\b)", blob, re.S):
            yield int(m.group(1)), m.group(2)

    font_cmaps = {}
    for num, body in _obj_dicts():
        tu = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", body)
        if not tu:
            continue
        tu_data = decoded.get(int(tu.group(1)))
        if not tu_data:
            continue
        cm = {}
        _parse_pdf_cmap(tu_data.decode("latin-1", "ignore"), cm)
        if cm:
            font_cmaps[num] = cm

    name_to_cmap = {}
    for num, body in _obj_dicts():
        if num not in font_cmaps:
            continue
        nm = re.search(rb"/Name\s*/([^\s/<>\[\]()]+)", body)
        if nm:
            name_to_cmap.setdefault(nm.group(1), font_cmaps[num])
    # Resource dictionaries: /Font << /F1 2 0 R ... >> (inline) or /Font N 0 R
    for fm in re.finditer(rb"/Font\s*<<(.*?)>>", blob, re.S):
        for pair in re.finditer(rb"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", fm.group(1)):
            target = int(pair.group(2))
            if target in font_cmaps:
                name_to_cmap.setdefault(pair.group(1), font_cmaps[target])
    plain_dicts = []
    for num, body in _obj_dicts():
        if num in font_cmaps or b"/Filter" in body:
            continue
        if re.match(rb"\s*<<.*>>\s*$", body, re.S):
            plain_dicts.append(body)
    for body in plain_dicts:
        for pair in re.finditer(rb"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", body):
            target = int(pair.group(2))
            if target in font_cmaps:
                name_to_cmap.setdefault(pair.group(1), font_cmaps[target])

    fallback = {}
    for cm in font_cmaps.values():
        fallback.update(cm)

    pieces, total = [], 0
    for head, data in streams:
        if b"BT" not in data:
            continue
        text = _pdf_stream_text(data, fallback, name_to_cmap)
        if text:
            pieces.append(text)
            total += len(text)
            if total >= TEXT_LIMIT:
                break
    text = _clean_text(" ".join(pieces))
    meaningful = sum(1 for ch in text[:4000] if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    return text if meaningful >= 6 else ""


def _odf_extract(path):
    """Extract visible text from OpenDocument (odt/ods/odp) packages."""
    try:
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo("content.xml")
            if info.file_size > 16 * 1024 * 1024:
                return ""
            with zf.open(info) as fh:
                data = fh.read(16 * 1024 * 1024)
        root = ET.fromstring(data)
        parts = [t.strip() for t in root.itertext() if t and t.strip()]
        return _clean_text(" ".join(parts))
    except Exception:
        return ""


def _ofd_extract(path):
    """Extract text from OFD documents (Chinese e-invoices, official papers)."""
    out, chars_left, budget = [], [TEXT_LIMIT], [12 * 1024 * 1024]
    try:
        with zipfile.ZipFile(path) as zf:
            names = sorted(n for n in zf.namelist()
                           if n.lower().endswith(".xml") and "/res/" not in n.lower())
            for name in names[:60]:
                if budget[0] <= 0 or chars_left[0] <= 0:
                    break
                info = zf.getinfo(name)
                if info.file_size > 4 * 1024 * 1024:
                    continue
                with zf.open(info) as fh:
                    data = fh.read(min(budget[0], 4 * 1024 * 1024))
                budget[0] -= len(data)
                try:
                    root = ET.fromstring(data)
                except Exception:
                    continue
                for el in root.iter():
                    if not isinstance(el.tag, str):
                        continue
                    if el.tag.rsplit("}", 1)[-1] == "TextCode" and el.text:
                        piece = el.text.strip()
                        if piece:
                            out.append(piece)
                            chars_left[0] -= len(piece)
                            if chars_left[0] <= 0:
                                break
        return _clean_text(" ".join(out))
    except Exception:
        return ""


def _xmind_extract(path):
    """Extract topic titles from XMind files (zip with content.json or content.xml)."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "content.json" in names:
                info = zf.getinfo("content.json")
                if info.file_size > 16 * 1024 * 1024:
                    return ""
                data = json.loads(zf.read(info).decode("utf-8", "ignore"))
                texts, chars_left, stack = [], [TEXT_LIMIT], [data]
                while stack and chars_left[0] > 0:
                    cur = stack.pop()
                    if isinstance(cur, dict):
                        title = cur.get("title")
                        if isinstance(title, str) and title.strip():
                            texts.append(title.strip())
                            chars_left[0] -= len(title)
                        stack.extend(cur.values())
                    elif isinstance(cur, list):
                        stack.extend(cur)
                return _clean_text(" ".join(texts))
            if "content.xml" in names:
                info = zf.getinfo("content.xml")
                if info.file_size > 16 * 1024 * 1024:
                    return ""
                root = ET.fromstring(zf.read(info))
                return _clean_text(" ".join(t.strip() for t in root.itertext() if t and t.strip()))
    except Exception:
        return ""
    return ""


def _zip_inner_names(path):
    """Return up to 120 member names of a zip archive (best effort, GBK aware)."""
    try:
        if not zipfile.is_zipfile(path):
            return ""
        with zipfile.ZipFile(path) as zf:
            names = []
            for info in zf.infolist()[:120]:
                if info.is_dir():
                    continue
                name = info.filename
                if not (info.flag_bits & 0x800):
                    try:
                        raw = name.encode("cp437")
                        try:
                            name = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            name = raw.decode("gb18030")
                    except Exception:
                        pass
                names.append(name)
            return " | ".join(names)[:6000]
    except Exception:
        return ""


def extract_document_text(path, file_type):
    ext = os.path.splitext(path)[1].lower()
    try:
        if os.path.getsize(path) > 80 * 1024 * 1024:
            return "", ""
        if ext in OOXML_DOC_EXTS:
            text, label = _ooxml_extract(path, "doc"), "DOCX 正文"
        elif ext in OOXML_SHEET_EXTS:
            text, label = _ooxml_extract(path, "sheet"), "XLSX 正文"
        elif ext in OOXML_SLIDE_EXTS:
            text, label = _ooxml_extract(path, "slide"), "PPTX 正文"
        elif ext == ".pdf":
            text, label = _pdf_extract(path), "PDF 正文"
        elif ext == ".epub":
            text, label = _epub_extract(path), "EPUB 正文"
        elif ext in ODF_EXTS:
            text, label = _odf_extract(path), "ODF 正文"
        elif ext in OFD_EXTS:
            text, label = _ofd_extract(path), "OFD 正文"
        elif ext in XMIND_EXTS:
            text, label = _xmind_extract(path), "XMind 大纲"
        elif ext == ".msg":
            text, label = _legacy_office_extract(path), "邮件正文"
        elif ext in LEGACY_DOC_EXTS:
            text, label = _legacy_office_extract(path), "旧版 Office 正文"
        elif ext in TEXT_EXTS:
            text, label = _read_plain(path, ext), "文本正文"
        elif file_type == "其他":
            with open(path, "rb") as fh:
                raw = fh.read(200 * 1024)
            if _looks_like_text(raw):
                text, label = _clean_text(_decode_bytes(raw)), "文本正文"
            else:
                return "", ""
        else:
            return "", ""
    except Exception:
        return "", ""
    return (text, label) if text else ("", "")


def _rules(name, content):
    return {"name": name, "content": content}


SEMANTIC_RULES = {
    "发票票据": _rules(
        [("发票", 4.2), ("票据", 3.4), ("增值税", 3.4), ("普票", 3.4), ("专票", 3.4), ("收据", 3.0),
         ("小票", 2.8), ("报销单", 2.4), ("电子发票", 3.8), ("开票", 2.8), ("数电票", 3.8),
         ("行程单", 3.2), ("火车票", 2.8), ("机票", 2.8), ("车票", 2.6),
         ("invoice", 3.8), ("receipt", 3.0), ("fapiao", 3.4)],
        [("发票号码", 3.8), ("价税合计", 3.6), ("纳税人识别号", 3.6), ("开票日期", 3.4),
         ("发票代码", 3.4), ("电子发票", 3.0), ("增值税", 2.8), ("发票", 2.2), ("invoice", 2.6),
         ("税额", 1.8), ("购买方", 1.8), ("销售方", 1.8), ("小写金额", 2.0), ("校验码", 2.2),
         ("发票专用章", 2.4), ("数电票", 3.2), ("开票人", 2.4)],
    ),
    "合同协议": _rules(
        [("合同", 4.2), ("协议", 3.8), ("合约", 3.0), ("契约", 3.0), ("补充协议", 3.8), ("劳动合同", 4.0),
         ("租赁合同", 4.0), ("租房合同", 4.0), ("保密协议", 4.0), ("竞业协议", 3.8), ("合作协议", 3.6),
         ("借款", 3.0), ("条款", 2.2), ("甲乙双方", 3.2), ("contract", 3.8), ("agreement", 3.4), ("nda", 3.0)],
        [("甲方", 2.4), ("乙方", 2.4), ("违约责任", 3.4), ("本合同", 2.8), ("合同", 2.0), ("协议", 1.8),
         ("签字盖章", 2.4), ("争议解决", 2.4), ("仲裁", 1.6), ("有效期", 1.2), ("盖章", 1.4),
         ("出租方", 1.8), ("承租方", 2.0), ("保密义务", 2.2), ("双方", 2.2),
         ("party a", 2.4), ("party b", 2.4), ("agreement", 2.2), ("contract", 2.2)],
    ),
    "证件材料": _rules(
        [("身份证", 4.2), ("护照", 4.0), ("驾驶证", 4.0), ("驾照", 3.8), ("行驶证", 4.0), ("户口本", 4.0),
         ("户口簿", 4.0), ("社保卡", 3.8), ("医保卡", 3.8), ("银行卡", 3.2), ("营业执照", 4.2),
         ("学位证", 3.8), ("毕业证", 3.8), ("学历", 3.0), ("学位", 2.8), ("证书", 2.8), ("资格证", 3.2),
         ("证件", 3.4), ("签证", 3.2), ("居住证", 3.4), ("出生证明", 3.8), ("结婚证", 3.6), ("房产证", 3.8),
         ("不动产", 3.2), ("公章", 2.6), ("印章", 2.4), ("扫描件", 2.0),
         ("idcard", 3.2), ("passport", 3.8), ("license", 2.4), ("certificate", 2.8)],
        [("居民身份证", 3.8), ("公民身份号码", 3.6), ("签发机关", 3.2), ("有效期限", 2.2),
         ("机动车驾驶证", 3.4), ("准驾车型", 3.2), ("营业执照", 3.4), ("统一社会信用代码", 2.8),
         ("护照", 2.8), ("户口", 2.0), ("法定代表人", 1.8), ("有效日期", 1.4), ("出生日期", 1.2)],
    ),
    "简历求职": _rules(
        [("简历", 4.2), ("履历", 3.8), ("求职", 3.8), ("应聘", 3.4), ("求职信", 3.8), ("面试", 2.6),
         ("招聘", 2.4), ("自我介绍", 2.6), ("工作经历", 3.0), ("个人履历", 3.8),
         ("resume", 3.8), ("cv", 3.0), ("cover letter", 3.4)],
        [("求职意向", 3.6), ("工作经历", 3.0), ("教育背景", 2.8), ("自我评价", 2.6), ("个人简历", 3.6),
         ("应聘", 2.8), ("期望薪资", 2.8), ("技能特长", 2.6), ("实习经历", 2.8), ("项目经验", 2.2),
         ("resume", 2.4), ("求职", 2.6)],
    ),
    "学习课件": _rules(
        [("课件", 4.2), ("讲义", 4.0), ("教案", 3.8), ("笔记", 3.2), ("作业", 3.2), ("教程", 3.6),
         ("课程", 3.4), ("网课", 3.6), ("教材", 3.4), ("慕课", 3.4), ("公开课", 3.2), ("高数", 3.2),
         ("线性代数", 3.2), ("概率论", 3.2), ("大学物理", 3.0), ("英语", 2.4), ("课堂", 2.6),
         ("知识点", 2.8), ("学习资料", 3.2), ("教学", 2.8), ("必修", 2.4), ("选修", 2.4),
         ("课程设计", 3.6), ("讲课", 3.2), ("听课", 3.0),
         ("lecture", 3.0), ("slides", 3.0), ("courseware", 3.4), ("homework", 3.0)],
        [("课件", 2.4), ("知识点", 2.4), ("例题", 2.6), ("课后作业", 2.8), ("课程", 1.8),
         ("教学目标", 2.8), ("教学重点", 2.6), ("教学难点", 2.6), ("课堂练习", 2.6), ("本章", 2.2),
         ("小结", 1.2), ("学分", 1.8), ("学期", 1.6), ("第一章", 2.4), ("第二章", 2.4), ("第三章", 2.4),
         ("第四章", 2.4), ("第五章", 2.4), ("第六章", 2.4), ("lecture", 2.0), ("chapter", 2.0),
         ("homework", 2.2)],
    ),
    "备考复习": _rules(
        [("试卷", 4.2), ("试题", 4.0), ("真题", 4.0), ("习题", 3.6), ("习题集", 3.8), ("答案", 3.4),
         ("考试", 3.2), ("复习", 3.4), ("复习资料", 3.6), ("考研", 3.4), ("四级", 3.2), ("六级", 3.2),
         ("雅思", 3.4), ("托福", 3.4), ("期末", 3.2), ("期中", 3.2), ("模拟卷", 3.8), ("模拟题", 3.8),
         ("押题", 3.8), ("错题", 3.6), ("错题本", 3.8), ("练习册", 3.6), ("题库", 3.8), ("选择题", 3.2),
         ("填空题", 3.2), ("判断题", 3.2), ("简答题", 3.2), ("冲刺", 3.0), ("大纲", 2.6),
         ("考试大纲", 3.4), ("公务员", 3.4), ("行测", 3.6), ("申论", 3.6), ("教资", 3.2), ("联考", 3.0),
         ("exam", 3.0), ("quiz", 3.2), ("midterm", 3.4)],
        [("单项选择题", 3.6), ("多项选择题", 3.4), ("选择题", 2.6), ("判断题", 2.6), ("填空题", 2.6),
         ("简答题", 2.6), ("论述题", 2.6), ("计算题", 2.6), ("参考答案", 3.4), ("正确答案", 3.0),
         ("考试时间", 3.0), ("考试科目", 3.0), ("满分", 2.8), ("得分", 2.2), ("答题卡", 3.2),
         ("考试大纲", 3.2), ("试卷", 2.8), ("试题", 2.6), ("真题", 2.6), ("错题", 2.4),
         ("复习", 2.0), ("考研", 2.6), ("押题", 3.0), ("模拟卷", 3.0), ("考试", 1.6)],
    ),
    "财务报销": _rules(
        [("报销", 4.0), ("账单", 3.2), ("对账", 3.2), ("对账单", 3.6), ("流水", 3.2), ("银行流水", 3.6),
         ("预算", 3.2), ("工资表", 3.6), ("薪资表", 3.6), ("工资", 3.0), ("薪资", 3.0), ("税务", 3.2),
         ("财报", 3.6), ("财务报表", 4.0), ("资产负债表", 4.0), ("利润表", 4.0), ("现金流量表", 4.0),
         ("凭证", 3.2), ("记账", 3.2), ("财务", 3.4), ("报表", 2.8), ("季度报表", 3.0), ("年度报表", 3.0),
         ("费用明细", 3.2), ("费用报销", 3.8), ("差旅", 2.6), ("回单", 3.0), ("付款申请", 3.0),
         ("应收", 2.8), ("应付", 2.8), ("台账", 2.8), ("明细表", 2.4), ("报销单", 3.2), ("发票汇总", 3.4),
         ("salary", 3.0), ("payroll", 3.4), ("expense", 3.0), ("finance", 3.0), ("budget", 3.0)],
        [("报销", 2.6), ("借方", 2.4), ("贷方", 2.4), ("资产负债表", 3.0), ("利润表", 2.8), ("现金流量", 2.6),
         ("营业收入", 2.2), ("净利润", 2.4), ("应付账款", 2.4), ("应收账款", 2.4), ("凭证号", 2.6),
         ("工资表", 2.8), ("实发工资", 3.0), ("应发工资", 3.0), ("个税", 2.2), ("对账单", 2.8),
         ("交易流水", 2.6), ("预算", 1.8), ("财务", 1.8), ("银行流水", 2.8), ("报销人", 2.4),
         ("报销金额", 2.6), ("费用", 2.0), ("合计", 1.0), ("税额", 1.2), ("科目余额", 2.4)],
    ),
    "论文文献": _rules(
        [("论文", 4.2), ("毕业论文", 4.4), ("学位论文", 4.4), ("文献", 4.0), ("文献综述", 4.2),
         ("期刊", 3.8), ("学术", 3.4), ("综述", 3.4), ("开题", 3.8), ("开题报告", 4.0), ("答辩", 3.6),
         ("投稿", 3.6), ("参考文献", 4.0), ("会议论文", 4.0), ("科研", 3.2), ("课题", 3.0),
         ("立项", 3.2), ("结题", 3.4), ("专著", 3.4),
         ("paper", 3.4), ("thesis", 3.8), ("dissertation", 3.8), ("journal", 3.6), ("preprint", 3.4),
         ("arxiv", 3.4)],
        [("参考文献", 3.0), ("文献综述", 3.2), ("研究背景", 2.2), ("研究方法", 2.4), ("引言", 2.2),
         ("关键词", 1.8), ("致谢", 3.0), ("学位论文", 3.0), ("指导教师", 2.2), ("指导老师", 2.0),
         ("摘要", 2.0), ("结论", 1.6), ("期刊", 2.6), ("abstract", 2.2), ("references", 2.6),
         ("中图分类号", 3.8), ("中图法分类号", 3.8), ("文章编号", 3.4), ("收稿日期", 3.2),
         ("修回日期", 2.8), ("通信作者", 2.8), ("基金项目", 2.4), ("学报", 3.4), ("doi", 2.4),
         ("keywords", 1.8), ("introduction", 1.8), ("manuscript received", 3.2),
         ("corresponding author", 2.8), ("journal of", 3.0), ("ieee transactions", 3.2),
         ("proceedings of", 2.8), ("vol.", 1.8)],
    ),
    "报告总结": _rules(
        [("报告", 3.2), ("总结", 3.4), ("汇报", 3.6), ("方案", 3.0), ("计划", 2.8), ("调研", 3.2),
         ("分析", 2.6), ("复盘", 3.2), ("周报", 3.6), ("月报", 3.6), ("年报", 3.2), ("季报", 3.6),
         ("策划", 3.0), ("提案", 3.0), ("可行性", 3.2), ("工作总结", 3.8), ("述职", 3.6),
         ("项目计划", 3.2), ("工作计划", 3.2), ("研究报告", 3.6), ("白皮书", 3.2), ("汇报材料", 3.4),
         ("路演", 3.0), ("商业计划", 3.4), ("分析报告", 3.4), ("总结报告", 3.6), ("调研报告", 3.6),
         ("方案设计", 3.0), ("规划", 2.8),
         ("report", 3.0), ("summary", 3.2), ("proposal", 3.0), ("review", 2.4)],
        [("摘要", 2.6), ("结论", 2.2), ("建议", 1.6), ("进展", 1.8), ("计划", 1.6), ("总结", 2.0),
         ("报告", 1.8), ("分析", 1.6), ("调研", 1.8), ("数据来源", 1.8), ("实施", 1.4), ("方案", 1.6),
         ("汇报", 1.8), ("目标", 1.2), ("关键结论", 2.6), ("目录", 0.8)],
    ),
    "会议记录": _rules(
        [("会议", 3.6), ("纪要", 4.0), ("会议纪要", 4.2), ("会议记录", 4.2), ("议程", 3.4), ("签到", 3.0),
         ("签到表", 3.2), ("例会", 3.6), ("周会", 3.6), ("月会", 3.4), ("晨会", 3.2), ("评审会", 3.4),
         ("讨论记录", 3.6), ("参会", 3.2), ("参会人员", 3.4), ("会议材料", 3.2), ("发言", 2.8),
         ("录音", 2.8), ("录音转写", 3.2), ("转写", 3.0), ("头脑风暴", 3.0), ("复盘会", 3.2), ("启动会", 3.2),
         ("总结会", 3.0), ("meeting", 3.2), ("minutes", 3.0), ("agenda", 3.0)],
        [("会议纪要", 3.4), ("会议时间", 3.0), ("会议地点", 3.0), ("参会人员", 3.2), ("参会人", 3.0),
         ("主持人", 2.4), ("记录人", 2.6), ("议题", 2.6), ("议程", 2.8), ("会议记录", 3.2), ("纪要", 2.8),
         ("决议", 2.2), ("待办事项", 2.4), ("行动项", 2.4), ("下次会议", 3.0), ("缺席", 2.0), ("列席", 2.4),
         ("attendees", 2.6), ("meeting", 2.2), ("action items", 2.4), ("会议", 2.0)],
    ),
    "说明手册": _rules(
        [("说明书", 4.2), ("手册", 3.8), ("指南", 3.6), ("操作手册", 4.0), ("使用说明", 4.0),
         ("用户手册", 4.0), ("帮助文档", 3.4), ("规格", 2.8), ("规格书", 3.6), ("参数", 2.4),
         ("保修", 2.8), ("保修卡", 3.2), ("安装指南", 3.6), ("快速入门", 3.4), ("常见问题", 3.2),
         ("使用手册", 4.0), ("用户指南", 3.6), ("操作指南", 3.6), ("维修手册", 3.8), ("保养手册", 3.6),
         ("产品说明", 3.4), ("manual", 3.2), ("guide", 3.0), ("readme", 3.4), ("datasheet", 3.4),
         ("spec", 2.6), ("faq", 3.0)],
        [("使用说明", 3.0), ("注意事项", 2.4), ("技术参数", 2.8), ("产品规格", 2.8), ("安装步骤", 2.6),
         ("保修", 2.4), ("售后服务", 2.4), ("常见问题", 2.6), ("警告", 1.6), ("请勿", 1.6),
         ("部件名称", 2.6), ("规格参数", 2.8), ("用户手册", 3.2), ("本手册", 3.0), ("操作步骤", 1.7),
         ("manual", 2.0), ("产品特点", 2.0), ("安全须知", 2.2)],
    ),
    "截图录屏": _rules(
        [("截图", 4.6), ("截屏", 4.4), ("截圖", 4.6), ("屏幕快照", 4.4), ("屏幕截图", 4.6),
         ("屏幕录屏", 4.4), ("录屏", 4.4), ("屏幕录制", 4.4), ("屏幕录像", 4.4), ("录屏文件", 4.4),
         ("screenshot", 4.4), ("screen shot", 4.4), ("screencapture", 4.2), ("screen capture", 4.2),
         ("screen recording", 4.2), ("screenrecord", 4.2), ("snipaste", 4.4)],
        [],
    ),
    "照片影像": _rules(
        [("照片", 3.6), ("相片", 3.6), ("拍照", 3.4), ("相机", 3.0), ("原图", 3.0), ("实拍", 3.0),
         ("合影", 3.4), ("自拍", 3.4), ("风景", 3.0), ("微信图片", 4.0), ("mmexport", 4.2),
         ("photo", 3.6), ("camera", 3.0)],
        [],
    ),
    "图片素材": _rules(
        [("设计", 3.2), ("素材", 3.6), ("海报", 3.6), ("模板", 3.0), ("logo", 3.2), ("banner", 3.2),
         ("图标", 3.0), ("草图", 3.2), ("原型", 3.2), ("界面", 3.0), ("壁纸", 3.0), ("表情包", 3.2),
         ("效果图", 3.4), ("插画", 3.4), ("摄影", 2.6), ("头像", 3.0), ("封面", 2.8),
         ("配图", 3.0), ("主视觉", 3.2), ("mockup", 3.4), ("wireframe", 3.4), ("poster", 3.2),
         ("template", 2.8), ("design", 3.0), ("ui", 2.4), ("ux", 2.2), ("icon", 2.6), ("字体", 2.4),
         ("色卡", 2.6), ("渲染", 2.8), ("施工图", 2.6), ("cad", 2.6), ("素材包", 3.4), ("素材库", 3.4),
         ("贴图", 2.8), ("纹理", 2.6), ("背景图", 2.8)],
        [],
    ),
    "视频影片": _rules(
        [("视频", 3.6), ("影片", 3.6), ("电影", 3.6), ("电视剧", 3.8), ("剧集", 3.6), ("动漫", 3.6),
         ("动画", 3.4), ("综艺", 3.6), ("纪录片", 3.8), ("短片", 3.2), ("影视", 3.6), ("预告片", 3.4),
         ("剪辑", 3.2), ("混剪", 3.2), ("录播", 3.0), ("直播回放", 3.4), ("蓝光", 3.4), ("字幕", 2.8),
         ("movie", 3.6), ("film", 3.2), ("episode", 3.2), ("trailer", 3.2), ("anime", 3.2),
         ("subtitle", 2.8)],
        [],
    ),
    "音乐音频": _rules(
        [("音乐", 3.8), ("歌曲", 3.8), ("歌单", 3.6), ("专辑", 3.6), ("单曲", 3.4), ("伴奏", 3.8),
         ("卡拉ok", 3.4), ("钢琴曲", 3.6), ("纯音乐", 3.8), ("轻音乐", 3.8), ("铃声", 3.6),
         ("古典", 3.0), ("交响", 3.2), ("演唱会", 3.2), ("播客", 3.4), ("电台", 3.2),
         ("ost", 3.4), ("music", 3.6), ("song", 3.6), ("album", 3.2), ("playlist", 3.4), ("bgm", 3.4),
         ("karaoke", 3.4), ("podcast", 3.2)],
        [("歌词", 2.4), ("作词", 2.6), ("作曲", 2.6), ("编曲", 2.4), ("演唱", 2.4)],
    ),
    "电子书": _rules(
        [("电子书", 4.2), ("小说", 3.8), ("全集", 3.4), ("完本", 3.6), ("精校", 3.6), ("畅销书", 3.2),
         ("丛书", 3.2), ("文集", 3.2), ("名著", 3.4), ("漫画", 3.6), ("绘本", 3.4), ("杂志", 3.2),
         ("有声书", 3.8),
         ("audiobook", 3.6), ("ebook", 3.8), ("e-book", 3.8), ("novel", 3.4), ("book", 2.4)],
        [("isbn", 3.2), ("出版社", 2.6), ("内容简介", 3.0), ("作者简介", 2.6), ("图书在版编目", 3.4),
         ("版权所有", 2.6), ("电子书", 2.4)],
    ),
    "安装软件": _rules(
        [("安装包", 4.2), ("安装程序", 4.0), ("安装文件", 3.8), ("安装", 2.8), ("免安装", 3.4),
         ("绿色版", 3.8), ("便携版", 3.8), ("便携", 3.0), ("破解版", 3.8), ("破解", 3.4), ("激活", 2.8),
         ("激活工具", 3.4), ("补丁", 3.2), ("驱动", 3.8), ("驱动程序", 3.8), ("固件", 3.6), ("刷机", 3.4),
         ("客户端", 2.8), ("桌面版", 3.0), ("正式版", 2.6), ("汉化", 3.2), ("注册机", 3.4),
         ("单文件版", 3.2), ("软件", 2.8), ("工具", 2.4), ("软件安装", 3.6), ("镜像", 2.6),
         ("setup", 3.4), ("installer", 3.6), ("install", 3.0), ("portable", 3.2), ("driver", 3.6),
         ("firmware", 3.6), ("crack", 3.0), ("repack", 3.2), ("keygen", 3.2)],
        [],
    ),
    "代码开发": _rules(
        [("源码", 4.2), ("源代码", 4.2), ("源码包", 4.2), ("项目源码", 4.4), ("代码", 3.6), ("脚本", 3.4),
         ("脚本工具", 3.6), ("程序", 2.6), ("前端", 3.0), ("后端", 3.2), ("前端项目", 3.8),
         ("后端项目", 3.8), ("项目", 2.0), ("工程", 2.8), ("开发", 2.2), ("编程", 3.2), ("爬虫", 3.4),
         ("算法", 2.8), ("数据库", 3.2), ("配置文件", 3.0), ("配置", 2.4), ("插件", 3.0),
         ("组件库", 3.4), ("脚手架", 3.4), ("接口", 2.2),
         ("docker", 3.2), ("api", 2.6), ("sdk", 3.2), ("python", 3.0), ("java", 3.0), ("repo", 3.0),
         ("github", 3.2), ("gitee", 3.2)],
        [],
    ),
    "压缩归档": _rules(
        [("压缩包", 4.0), ("压缩文件", 3.8), ("压缩", 3.0), ("备份", 3.6), ("备份文件", 3.6),
         ("归档", 3.6), ("打包", 3.4), ("打包下载", 3.8), ("合集", 2.8), ("合集包", 3.4),
         ("backup", 3.6), ("archive", 3.4)],
        [],
    ),
}

# File-type priors: generic images/media/programs get a sensible default that
# stronger keyword evidence can still override.
SEMANTIC_PRIORS = {
    "图片": ("图片素材", 2.6, "图片文件默认归入图片素材"),
    "视频": ("视频影片", 3.2, "视频文件默认归入视频影片"),
    "音频": ("音乐音频", 3.2, "音频文件默认归入音乐音频"),
    "安装包": ("安装软件", 3.4, "安装程序默认归入安装软件"),
    "代码": ("代码开发", 3.4, "代码文件默认归入代码开发"),
    "压缩包": ("压缩归档", 2.8, "压缩包默认归入压缩归档"),
}

# Extension priors refine type-level defaults for formats with a clear purpose.
SEMANTIC_EXT_PRIORS = {
    ".epub": ("电子书", 3.6, "EPUB 电子书格式"),
    ".mobi": ("电子书", 3.6, "MOBI 电子书格式"),
    ".azw3": ("电子书", 3.6, "AZW3 电子书格式"),
    ".azw": ("电子书", 3.6, "AZW 电子书格式"),
    ".chm": ("电子书", 3.2, "CHM 电子书格式"),
    ".cbz": ("电子书", 3.2, "漫画电子书格式"),
    ".cbr": ("电子书", 3.2, "漫画电子书格式"),
}

_SEMANTIC_ASCII = re.compile(r"^[\x20-\x7e]+$")


def _make_matcher(keyword):
    kw = keyword.lower()
    if _SEMANTIC_ASCII.match(kw):
        return (True, re.compile(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])"))
    return (False, re.sub(r"\s+", "", kw))


SEMANTIC_COMPILED = {}
for _cat, _rule in SEMANTIC_RULES.items():
    SEMANTIC_COMPILED[_cat] = {
        "name": [(k, _make_matcher(k), w) for k, w in _rule["name"]],
        "content": [(k, _make_matcher(k), w) for k, w in _rule["content"]],
    }

SEMANTIC_PATTERNS = [
    ("学习课件", r"第[一二三四五六七八九十百零0-9]{1,3}[章节讲课篇]", 3.2),
    ("视频影片", r"(?<![a-z])s\d{1,2}e\d{1,2}(?![a-z0-9])", 3.4),
    ("视频影片", r"第\d{1,3}[集期]", 3.0),
    ("视频影片", r"(?:^|[^a-z0-9])(1080p|1440p|2160p|4k|bluray|web-?dl|webrip|hdtv|x264|x265|hevc)(?:[^a-z0-9]|$)", 3.6),
    ("截图录屏", r"^(screenshot|screen_?shot|screen_?capture|screencap|snipaste|snip_|screen_?recording|screenrecord)", 4.4),
    ("照片影像", r"^(img|dsc|dscn|pxl|mvimg|photo|pic|camera|wx_camera)[_-]?\d", 4.2),
]
SEMANTIC_PATTERNS_COMPILED = [(cat, re.compile(pat), weight) for cat, pat, weight in SEMANTIC_PATTERNS]


def _kw_count(matcher, norm_text, compact_text):
    is_ascii, pattern = matcher
    if is_ascii:
        return len(pattern.findall(norm_text))
    return compact_text.count(pattern)


def _semantic_compute(path, file_type, name):
    stem = os.path.splitext(name)[0].lower()
    name_norm = " ".join(stem.split())
    name_compact = re.sub(r"\s+", "", name_norm)
    text, source = extract_document_text(path, file_type)
    content_norm = " ".join(text[:40000].lower().split())
    content_compact = re.sub(r"\s+", "", content_norm)

    zip_norm, zip_compact = "", ""
    if file_type == "压缩包":
        zip_text = _zip_inner_names(path).lower()
        if zip_text:
            zip_norm = " ".join(zip_text.split())
            zip_compact = re.sub(r"\s+", "", zip_norm)

    scores = {c: 0.0 for c in SEMANTIC_NAMES}
    evidence = {c: [] for c in SEMANTIC_NAMES}
    name_basis, content_basis, zip_basis = set(), set(), set()

    soft_type = file_type in ("安装包", "代码")
    for cat, rules in SEMANTIC_COMPILED.items():
        factor = 1.0 if (not soft_type or cat in ("安装软件", "代码开发")) else 0.4
        for kw, matcher, weight in rules["name"]:
            if _kw_count(matcher, name_norm, name_compact):
                scores[cat] += weight * factor
                name_basis.add(cat)
                evidence[cat].append((weight * factor, "文件名含「%s」" % kw))
        if content_norm:
            for kw, matcher, weight in rules["content"]:
                count = _kw_count(matcher, content_norm, content_compact)
                if count:
                    pts = weight * min(1.5, 1.0 + 0.25 * (count - 1))
                    scores[cat] += pts
                    content_basis.add(cat)
                    evidence[cat].append((pts, "正文含「%s」" % kw))
        if zip_norm:
            for kw, matcher, weight in rules["name"]:
                count = _kw_count(matcher, zip_norm, zip_compact)
                if count:
                    pts = weight * 0.7 * min(2.0, 1.0 + 0.25 * (count - 1))
                    scores[cat] += pts
                    zip_basis.add(cat)
                    evidence[cat].append((pts, "包内含「%s」" % kw))
    for cat, pattern, weight in SEMANTIC_PATTERNS_COMPILED:
        m = pattern.search(name_compact) or pattern.search(name_norm)
        if m:
            scores[cat] += weight
            name_basis.add(cat)
            evidence[cat].append((weight, "文件名含「%s」" % m.group(0)))
        elif zip_norm:
            zm = pattern.search(zip_norm) or pattern.search(zip_compact)
            if zm:
                pts = weight * 0.6
                scores[cat] += pts
                zip_basis.add(cat)
                evidence[cat].append((pts, "包内含「%s」" % zm.group(0)))

    prior = SEMANTIC_PRIORS.get(file_type)
    if prior:
        prior_cat, pts, reason = prior
        scores[prior_cat] += pts
        evidence[prior_cat].append((pts, reason))
    ext_prior = SEMANTIC_EXT_PRIORS.get(os.path.splitext(name)[1].lower())
    if ext_prior:
        prior_cat, pts, reason = ext_prior
        scores[prior_cat] += pts
        evidence[prior_cat].append((pts, reason))

    ranked = sorted(((scores[c], c) for c in SEMANTIC_NAMES if c != SEMANTIC_FALLBACK),
                    key=lambda x: x[0], reverse=True)
    best_score, best_cat = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else 0.0
    margin = best_score - second
    excerpt = _clean_text(text, 96) if text else ""

    if best_score < SEMANTIC_MIN_SCORE:
        return {
            "category": SEMANTIC_FALLBACK, "confidence": "low",
            "score": round(best_score, 1), "reasons": ["未命中足够的语义关键词"],
            "basis": "fallback", "source": source, "excerpt": excerpt,
        }

    if best_cat in content_basis:
        basis = "content"
    elif best_cat in name_basis:
        basis = "name"
    elif best_cat in zip_basis:
        basis = "zip"
    else:
        basis = "type"
    if basis == "type":
        confidence = "high"
    elif best_score >= 5.5 and margin >= 1.5:
        confidence = "high"
    elif best_score >= 3.2 and margin >= 0.8:
        confidence = "medium"
    else:
        confidence = "low"

    reasons, seen = [], set()
    for _pts, reason in sorted(evidence[best_cat], key=lambda x: x[0], reverse=True):
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)
        if len(reasons) >= 3:
            break
    return {
        "category": best_cat, "confidence": confidence, "score": round(best_score, 1),
        "reasons": reasons, "basis": basis, "source": source, "excerpt": excerpt,
    }


def semantic_categorize(path, file_type, name):
    """Classify one file semantically; results are cached by path + mtime + size."""
    fallback = {
        "category": SEMANTIC_FALLBACK, "confidence": "low", "score": 0.0,
        "reasons": ["快捷方式不参与语义归类"], "basis": "fallback", "source": "", "excerpt": "",
    }
    if file_type == "快捷方式":
        return fallback
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size, file_type)
    except OSError:
        fallback["reasons"] = ["无法读取文件信息"]
        return fallback
    key = norm(path)
    with SEMANTIC_LOCK:
        cached = SEMANTIC_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    result = _semantic_compute(path, file_type, name)
    with SEMANTIC_LOCK:
        SEMANTIC_CACHE[key] = (sig, result)
        if len(SEMANTIC_CACHE) > SEMANTIC_CACHE_LIMIT:
            for old in list(SEMANTIC_CACHE)[:500]:
                SEMANTIC_CACHE.pop(old, None)
    return result


# ---------------------------------------------------------------- scanning

def snapshot_id(path, st):
    # A compact, stable preview identifier. The browser cannot supply arbitrary source paths.
    meta = (norm(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            getattr(st, "st_file_attributes", 0))
    return hashlib.blake2s(repr(meta).encode("utf8"), digest_size=16).hexdigest()


def annotate(item):
    if item["protected"]:
        item["semantic"] = {"category": SEMANTIC_FALLBACK, "confidence": "low",
                            "reasons": [item["protected"]], "basis": "fallback"}
    else:
        item["semantic"] = semantic_categorize(item["path"], item["category"], item["name"])


def grouped(files, names, semantic=False):
    buckets = {name: [] for name in names}
    for item in files:
        key = item["semantic"]["category"] if semantic else item["category"]
        buckets[key].append(item)
    return [{"name": key, "count": len(rows), "size": sum(f["size"] for f in rows),
             "files": rows} for key, rows in buckets.items()]


def scan_desktop(settings, extra_skip=None, semantic=True, compact=False, folders_needed=True, only=None):
    target = resolved_target(settings)
    skip = {norm(target)}
    for item in extra_skip or []:
        skip.add(norm(item))
    roots = desktop_roots(settings)
    files, folders, warnings = [], [], []
    for root in roots:
        source = "公共桌面" if PUBLIC_DESKTOP and same_path(root, PUBLIC_DESKTOP) else "桌面"
        try:
            iterator = os.scandir(root)
        except OSError as exc:
            warnings.append(str(exc))
            continue
        with iterator:
            for entry in iterator:
                try:
                    name = entry.name
                    if name.lower() in IGNORED_NAMES:
                        continue
                    # NTFS directory entries may have a stale write time and no file ID.
                    # Use the same authoritative metadata at preview and execution time.
                    st = os.stat(entry.path, follow_symlinks=False)
                    attrs = getattr(st, "st_file_attributes", 0)
                    if attrs & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM):
                        continue
                    path = entry.path
                    if entry.is_dir(follow_symlinks=False):
                        if (not folders_needed or norm(path) in skip or
                                attrs & (0x400 | CLOUD_ONLY) or is_within(target, path) or is_within(DATA_DIR or BASE_DIR, path)
                                or is_within(BASE_DIR, path)):
                            continue
                        items = count_items(path)
                        folders.append({
                            "name": name, "path": path, "source": source,
                            "items": items, "itemsCapped": items >= 500, "id": snapshot_id(path, st),
                            "mtime": int(st.st_mtime),
                        })
                    elif entry.is_file(follow_symlinks=False):
                        ident = snapshot_id(path, st)
                        if only is not None and ident not in only:
                            continue
                        ext = os.path.splitext(name)[1].lower().lstrip(".")
                        detail = settings.get("rules", {}).get(ext) or classify(path, ext, attrs)
                        category = broad(detail)
                        protected = ("仅在线" if attrs & CLOUD_ONLY else
                                     "下载或写入中" if ext in IN_PROGRESS or name.startswith("~$") else "")
                        item = {
                            "id": ident, "name": name, "path": path, "source": source,
                            "category": category, "detail": detail, "protected": protected,
                            "ext": ext, "size": st.st_size, "mtime": int(st.st_mtime),
                        }
                        if semantic:
                            annotate(item)
                        files.append(item)
                except OSError as exc:
                    if len(warnings) < 10:
                        warnings.append(str(exc))
    files.sort(key=lambda x: x["name"].casefold())
    folders.sort(key=lambda x: x["name"].lower())

    return {
        "warnings": warnings, "detailNames": DETAIL_NAMES, "semanticNames": SEMANTIC_NAMES,
        "categories": grouped(files, CATEGORY_NAMES),
        "semanticCategories": grouped(files, SEMANTIC_NAMES, True) if semantic and not compact else [],
        "folders": folders,
        "target": target,
        "stats": {
            "fileCount": len(files), "folderCount": len(folders),
            "totalSize": sum(f["size"] for f in files),
        },
    }


def history_state():
    history = read_history()
    recent = []
    for h in reversed(history):
        if not isinstance(h, dict) or not h.get("ops"):
            continue
        recent.append({
            "id": h.get("id", ""), "time": h.get("time"), "kind": h.get("kind"),
            "mode": h.get("mode", "move"), "undone": bool(h.get("undone")),
            "count": sum(not op.get("restored") for op in h["ops"]),
            "target": h.get("target", ""), "label": h.get("label", ""),
        })
    last = next((item for item in recent if not item["undone"]), None)
    return {"canUndo": bool(last), "last": last, "recent": recent}


def build_state(view="full", progress=None):
    with ACTION_LOCK:
        settings = load_settings()
        data = scan_desktop(settings, semantic=False)
        data["settings"] = settings
        try:
            recover_pending()
            data["history"] = history_state()
        except (ValueError, OSError) as exc:
            data["warnings"].append(str(exc))
            data["history"] = {"canUndo": False, "last": None, "recent": []}
        data["desktop"] = USER_DESKTOP
        data["publicDesktop"] = PUBLIC_DESKTOP
        data["version"] = VERSION
    # A slow PDF must not block refresh, switching back to format, or other requests.
    # Snapshots are revalidated under ACTION_LOCK before a transfer.
    if view != "fast":
        files = [f for cat in data["categories"] for f in cat["files"]]
        with ANALYSIS_SLOT:
            for index, item in enumerate(files, 1):
                if progress and not progress.begin(index, len(files), item["name"]):
                    return {"stopped": True}
                annotate(item)
        if view == "full":
            data["semanticCategories"] = grouped(files, SEMANTIC_NAMES, True)
    return data


# ---------------------------------------------------------------- actions

def read_history():
    try:
        with open(HISTORY_FILE, encoding="utf8") as file:
            history = json.load(file)
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError("整理记录已损坏，请先备份并检查 history.json") from exc
    if not isinstance(history, list) or any(
            not isinstance(h, dict) or not isinstance(h.get("target"), str)
            or not isinstance(h.get("ops"), list) or not isinstance(h.get("id"), str)
            or any(not isinstance(op, dict) or not isinstance(op.get("src"), str)
                   or not isinstance(op.get("dst"), str) for op in h["ops"]) for h in history):
        raise ValueError("整理记录格式异常，请检查 history.json")
    return history


def history_entry(ident):
    with ACTION_LOCK:
        for entry in reversed(read_history()):
            if entry["id"] == ident:
                return entry
    raise ValueError("找不到这条记录，请重新刷新")


def history_page(ident, page, query):
    entry = history_entry(ident)
    term = str(query or "").casefold().strip()
    ops = entry["ops"]
    if term:
        ops = [op for op in ops if term in op["src"].casefold() or term in op["dst"].casefold()]
    size = 60
    pages = max(1, (len(ops) + size - 1) // size)
    page = max(0, min(pages - 1, int(page or 0)))
    return {"count": len(ops), "page": page, "pages": pages,
            "items": [{"src": op["src"], "dst": op["dst"],
                       "restored": bool(entry.get("undone") or op.get("restored"))}
                      for op in ops[page * size: (page + 1) * size]]}


def finish_batch(entry, ops, recovered=False):
    if not ops:
        return
    history = read_history()
    if any(item.get("id") == entry["id"] for item in history):
        return  # The process stopped after replace but before removing its journal.
    label = ("转移 %d 个文件夹" if entry["kind"] == "folders" else
             "收纳 %d 个重复文件" if entry["kind"] == "duplicates" else
             "复制 %d 个文件" if entry["mode"] == "copy" else "整理 %d 个文件")
    entry.update(label=("中断恢复 · " if recovered else "") + label % len(ops), ops=ops)
    save_json(HISTORY_FILE, (history + [entry])[-50:])


def recover_pending():
    """Recover records, never replay a filesystem action on startup."""
    path = HISTORY_FILE + ".pending"
    if not os.path.exists(path):
        return
    with open(path, encoding="utf8") as file:
        header = file.readline()
        if not header.endswith("\n"):
            raise ValueError("上次整理的记录不完整，请检查 history.json.pending")
        entry = json.loads(header)
        ops = []
        candidate = None
        for line in file:
            if not line.endswith("\n"):
                break
            record = json.loads(line)
            if "start" in record:
                candidate = record["start"]
            else:
                if "done" in record:
                    ops.append(record["done"])
                candidate = None
        # An interrupted same-volume rename can be identified by the original file ID.
        # Never infer ownership of a copy from its name alone.
        if candidate and entry["mode"] == "move" and not os.path.lexists(candidate["src"]):
            try:
                if transfers.identity(candidate["dst"]) == candidate["identity"]:
                    ops.append(candidate)
            except OSError:
                pass
    finish_batch(entry, ops, recovered=True)
    os.unlink(path)


def run_batch(plan, kind, target, mode="move", scheme="type", progress=None, check=None):
    """Write an intent before each transfer. The journal is local to this data profile."""
    recover_pending()
    read_history()  # refuse to overwrite an unreadable history
    entry = dict(id=uuid.uuid4().hex, time=time.time(), kind=kind, mode=mode,
                 target=target, scheme=scheme, undone=False)
    ops, errors = [], []
    journal = HISTORY_FILE + ".pending"
    with open(journal, "x", encoding="utf8") as file:
        def write(record):
            file.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            file.flush()

        write(entry)
        for index, (src, key, expected) in enumerate(plan, 1):
            name = os.path.basename(src)
            if progress and not progress.begin(index, len(plan), name):
                break
            try:
                if check is not None:
                    check(expected)
                parent = os.path.join(target, key) if key else target
                if not is_within(parent, target):
                    raise OSError("分类文件夹指向目标目录外部")
                ensure_dir(parent)
                dst = unique_path(os.path.join(parent, name), is_dir=kind == "folders")
                if snapshot_id(src, os.stat(src, follow_symlinks=False)) != expected:
                    raise OSError("项目已变化，请重新预览")
                op = dict(src=src, dst=dst, identity=transfers.identity(src))
            except OSError as exc:
                errors.append({"name": name, "error": str(exc)})
                continue
            write({"start": op})
            try:
                transfers.transfer(src, dst, copy=mode == "copy")
                op["identity"] = transfers.identity(dst)
            except OSError as exc:
                write({"failed": True})
                errors.append({"name": name, "error": str(exc)})
                continue
            ops.append(op)
            write({"done": op})
            if mode == "copy" and progress:
                progress.copied.append(expected)
        os.fsync(file.fileno())
    finish_batch(entry, ops)
    os.unlink(journal)
    return len(ops), errors


def check_selection(ids):
    if not isinstance(ids, list) or not ids or any(
            not isinstance(i, str) or not re.fullmatch("[0-9a-f]{32}", i) for i in ids):
        raise ValueError("没有有效的预览记录，请刷新后重新选择")
    return set(ids)


def find_duplicates(progress):
    import duplicates
    with ACTION_LOCK:
        data = scan_desktop(load_settings(), semantic=False, folders_needed=False)
    files = [item for cat in data["categories"] for item in cat["files"]]
    with ANALYSIS_SLOT:
        result = duplicates.find(files, snapshot_id, progress)
    result.update(target=data["target"], warnings=data["warnings"])
    return result


def collect_duplicates(pairs, target, progress):
    import duplicates
    if not isinstance(pairs, dict) or not pairs:
        raise ValueError("请勾选需要收纳的副本")
    selected = check_selection(list(pairs))
    keepers = check_selection(list(pairs.values()))
    if selected & keepers:
        raise ValueError("每组重复文件至少保留一份")
    with ACTION_LOCK:
        settings = load_settings()
        current_target = resolved_target(settings)
        if not isinstance(target, str) or not same_path(target, current_target):
            raise ValueError("整理目标已变化，请重新查重")
        if any(same_path(current_target, root) for root in desktop_roots(settings)):
            raise ValueError("请选择桌面以外的目录或桌面中的子文件夹")
        needed = selected | keepers
        data = scan_desktop(settings, semantic=False, folders_needed=False, only=needed)
        files = {f["id"]: f for cat in data["categories"] for f in cat["files"]}
        if set(files) != needed:
            raise ValueError("部分文件已改变，请重新查重")

        def check(ident):
            duplicates.verify(files[ident], files[pairs[ident]], snapshot_id)

        plan = [(files[ident]["path"], "重复文件", ident) for ident in pairs]
        count, errors = run_batch(plan, "duplicates", current_target, progress=progress, check=check)
        return {"moved": count, "errors": errors, "target": os.path.join(current_target, "重复文件")}


def organize_files(category_names, target, mode="move", scheme="type", ids=None, progress=None):
    names = {"type": CATEGORY_NAMES, "detail": DETAIL_NAMES, "semantic": SEMANTIC_NAMES}.get(scheme)
    if not names or mode not in ("move", "copy"):
        raise ValueError("未知的分类方式或操作")
    if not isinstance(category_names, list) or not category_names:
        raise ValueError("没有选择要整理的分类")
    selected = {c for c in names if c in category_names}
    if not selected:
        raise ValueError("请选择有效的分类")
    wanted = check_selection(ids)
    with ACTION_LOCK:
        settings = load_settings()
        roots = desktop_roots(settings)
        target = (target or "").strip() or resolved_target(settings)
        target = os.path.abspath(target)
        if not same_path(target, resolved_target(settings)):
            raise ValueError("整理目标已经改变，请刷新后重新确认")
        if not roots or any(same_path(root, target) for root in roots):
            raise ValueError("请选择桌面以外的目录或桌面中的子文件夹")
        if os.path.exists(target) and not os.path.isdir(target):
            raise ValueError("目标位置不是文件夹")
        data = scan_desktop(settings, semantic=scheme == "semantic", compact=True,
                            folders_needed=False, only=wanted)
        plan = []
        for cat in data["categories"]:
            for item in cat["files"]:
                key = item["semantic"]["category"] if scheme == "semantic" else (
                    item["detail"] if scheme == "detail" else item["category"])
                if key in selected and not item["protected"]:
                    plan.append((item, key))
        # Validate the entire preview before the first move. New files never join a batch.
        if {f["id"] for f, key in plan} != wanted:
            raise ValueError("预览中的文件已改变、不可用或分类不一致，未开始整理，请刷新后重试")
        count, errors = run_batch([(f["path"], key, f["id"]) for f, key in plan],
                                  "organize", target, mode, scheme, progress)
        return {"moved": count if mode == "move" else 0, "copied": count if mode == "copy" else 0,
                "errors": errors, "target": target, "skipped": len(errors), "scheme": scheme}


def move_folders(paths, destination, ids=None, progress=None):
    with ACTION_LOCK:
        return _move_folders(paths, destination, ids, progress)


def _move_folders(paths, destination, ids, progress):
    wanted = check_selection(ids)
    settings = load_settings()
    roots = desktop_roots(settings)
    if not isinstance(paths, list) or not paths:
        raise ValueError("没有选择文件夹")
    dest = (destination or "").strip()
    if not dest:
        raise ValueError("请选择目标位置")
    dest = os.path.abspath(os.path.expandvars(os.path.expanduser(dest)))
    if os.path.exists(dest) and not os.path.isdir(dest):
        raise ValueError("目标位置不是文件夹：%s" % dest)

    sources, errors = [], []
    current = {}
    for raw in paths:
        if not isinstance(raw, str):
            continue
        src = os.path.abspath(raw)
        if not os.path.isdir(src):
            errors.append({"name": os.path.basename(src), "error": "文件夹不存在"})
            continue
        parent = os.path.dirname(os.path.normpath(src))
        if not any(same_path(parent, root) for root in roots):
            errors.append({"name": os.path.basename(src), "error": "不在桌面上"})
            continue
        if (is_within(resolved_target(settings), src) or is_within(BASE_DIR, src)
                or is_within(DATA_DIR, src) or same_path(parent, dest)):
            errors.append({"name": os.path.basename(src), "error": "这是整理目标文件夹"})
            continue
        st = os.stat(src, follow_symlinks=False)
        if getattr(st, "st_file_attributes", 0) & (FILE_ATTRIBUTE_SYSTEM | FILE_ATTRIBUTE_HIDDEN | 0x400 | CLOUD_ONLY):
            raise ValueError("不能移动系统目录、隐藏目录或链接")
        current[src] = snapshot_id(src, st)
        if src not in sources:
            sources.append(src)
    if set(current.values()) != wanted or len(sources) != len(paths):
        raise ValueError("文件夹状态发生变化或目标位置无效，请刷新后重试")
    if not sources:
        raise ValueError("没有可移动的文件夹")

    for src in sources:
        if is_within(dest, src):
            raise ValueError("目标位置不能位于要移动的文件夹「%s」内部" % os.path.basename(src))

    count, errors = run_batch([(src, "", current[src]) for src in sources], "folders", dest, progress=progress)
    if count:
        recent = [dest] + [p for p in settings.get("recent_destinations", []) if not same_path(p, dest)]
        settings["recent_destinations"] = recent[:5]
        save_settings(settings)
    return {"moved": count, "errors": errors, "target": dest}


def undo_last(entry_id=None, progress=None):
    with ACTION_LOCK:
        recover_pending()
        history = read_history()
        entry = next((h for h in reversed(history) if isinstance(h, dict) and not h.get("undone")
                      and (entry_id is None or h.get("id", "") == entry_id)), None)
        if entry is None:
            raise ValueError("该操作已经撤销或记录不存在，请刷新")
        restored, errors = 0, []
        pending = [op for op in reversed(entry["ops"]) if not op.get("restored")]
        for index, op in enumerate(pending, 1):
            src, dst = op.get("src"), op.get("dst")
            if progress and not progress.begin(index, len(pending), os.path.basename(src)):
                break
            try:
                if not dst or not os.path.exists(dst):
                    raise OSError("项目已不在整理位置")
                if not is_within(dst, entry["target"]):
                    raise OSError("目标路径已改变")
                if op.get("identity") and transfers.identity(dst) != op["identity"]:
                    raise OSError("目标项目已被替换，已保留")
                if entry.get("mode") == "copy":
                    transfers.undo_copy(op)
                else:
                    if os.path.lexists(src):
                        raise OSError("原位置已有同名项目，请处理后重试")
                    ensure_dir(os.path.dirname(src))
                    transfers.transfer(dst, src)
                op["restored"] = True
                restored += 1
            except OSError as exc:
                errors.append({"name": os.path.basename(src or dst or "?"), "error": str(exc)})
        entry["undone"] = all(op.get("restored") for op in entry["ops"])
        if entry["undone"]:
            entry["undoneAt"] = time.time()
        save_json(HISTORY_FILE, history)
        return {"restored": restored, "errors": errors, "label": entry.get("label", "操作")}


def update_settings(payload):
    with ACTION_LOCK:
        settings = load_settings()
        if "target" in payload:
            raw = str(payload.get("target") or "").strip()
            if raw:
                raw = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
                if os.path.exists(raw) and not os.path.isdir(raw):
                    raise ValueError("目标位置不是文件夹")
            settings["target"] = raw
        if "rules" in payload:
            settings["rules"] = rule_map(payload["rules"], strict=True)
        if "include_public" in payload:
            settings["include_public"] = bool(payload.get("include_public"))
        save_settings(settings)
        return {"settings": settings, "target": resolved_target(settings)}


def pick_folder(initial):
    from win_shell import choose_folder
    return choose_folder(initial if initial and os.path.isdir(initial) else USER_DESKTOP)


def open_path(path, reveal=False):
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise ValueError("路径不存在")
    settings = load_settings()
    allowed = desktop_roots(settings) + [resolved_target(settings)]
    if not any(is_within(path, root) for root in allowed):
        raise ValueError("只能打开桌面或整理目标中的项目")
    if reveal and os.path.isfile(path):
        subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)])
    else:
        os.startfile(path)


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "DesktopTidy/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; "
                         "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        super().end_headers()

    def _local_request(self):
        port = self.server.server_address[1]
        if self.headers.get("Host", "").lower() not in ("127.0.0.1:%s" % port, "localhost:%s" % port):
            self._error("仅限本机访问", 403)
            return False
        self.server.last_request = time.monotonic()
        return True

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ok(self, data=None):
        self._json({"ok": True, "data": data})

    def _error(self, message, status=400):
        self._json({"ok": False, "error": str(message)}, status)

    def _guard_post(self):
        if self.headers.get("X-Desktop-Tidy") != "1":
            self._error("forbidden", 403)
            return False
        origin = self.headers.get("Origin")
        if origin:
            port = self.server.server_address[1]
            allowed = {"http://127.0.0.1:%d" % port, "http://localhost:%d" % port}
            if origin not in allowed:
                self._error("forbidden origin", 403)
                return False
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            self._error("expected application/json", 415)
            return False
        return True

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 8 * 1024 * 1024:
            raise ValueError("invalid body")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求格式不正确")
        return data

    def do_GET(self):
        if not self._local_request():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/health":
                self._json({"ok": True, "app": APP_ID, "version": VERSION, "profile": profile_id(),
                            "idleExit": bool(getattr(self.server, "idle_exit", False))})
                return
            if path == "/api/progress":
                self._ok(TaskProgress.status(parse_qs(parsed.query).get("job", [None])[0]))
                return
            if path == "/api/state":
                params = parse_qs(parsed.query)
                with TaskProgress(params.get("job", [None])[0]) as job:
                    data = build_state(params.get("view", ["full"])[0], job)
                self._ok(data)
                return
            if path == "/api/thumb":
                self._thumb(parse_qs(parsed.query).get("path", [""])[0])
                return
            self._static(path)
        except ValueError as exc:
            self._error(exc)
        except Exception as exc:
            log("GET %s failed: %s\n%s" % (path, exc, traceback.format_exc()))
            self._error("服务器错误：%s" % exc, 500)

    def _static(self, path):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not is_within(full, WEB_DIR) or not os.path.isfile(full):
            self.send_error(404)
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}.get(
                     ext, "application/octet-stream")
        with open(full, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _thumb(self, raw):
        path = os.path.abspath(raw)
        if not path or not os.path.isfile(path):
            self.send_error(404)
            return
        settings = load_settings()
        if not any(is_within(path, root) for root in desktop_roots(settings)):
            self.send_error(403)
            return
        ext = os.path.splitext(path)[1].lower()
        if (ext not in THUMB_EXTS or os.path.getsize(path) > 12 * 1024 * 1024
                or getattr(os.stat(path), "st_file_attributes", 0) & CLOUD_ONLY):
            self.send_error(415)
            return
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
                 ".ico": "image/x-icon"}.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.send_header("Cache-Control", "private, max-age=120")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, 128 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self._local_request() or not self._guard_post():
            return
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path == "/api/state":
                self._ok(build_state())
            elif path == "/api/cancel":
                self._ok(TaskProgress.status(payload.get("job"), cancel=True))
            elif path == "/api/history":
                self._ok(history_page(payload.get("id"), payload.get("page"), payload.get("query")))
            elif path == "/api/history-folder":
                target = history_entry(payload.get("id"))["target"]
                if not os.path.isdir(target):
                    raise ValueError("此记录中的目标文件夹已不存在")
                os.startfile(target)
                self._ok({})
            elif path == "/api/duplicates":
                with TaskProgress(payload.get("job")) as job:
                    data = find_duplicates(job)
                self._ok(data)
            elif path in ("/api/organize", "/api/move-folders", "/api/undo", "/api/collect-duplicates"):
                with TaskProgress(payload.get("job")) as job:
                    if path == "/api/organize":
                        data = organize_files(payload.get("categories") or [],
                                      payload.get("target") or "",
                                      payload.get("mode") or "move",
                                      payload.get("scheme") or "type", payload.get("ids"), job)
                        if payload.get("mode") == "copy":
                            data["copiedIds"] = job.copied
                    elif path == "/api/collect-duplicates":
                        data = collect_duplicates(payload.get("pairs"), payload.get("target"), job)
                    elif path == "/api/move-folders":
                        data = move_folders(payload.get("folders") or [], payload.get("destination") or "",
                                            payload.get("ids"), job)
                    else:
                        if not isinstance(payload.get("id"), str):
                            raise ValueError("请指定要撤销的记录")
                        data = undo_last(payload["id"], job)
                    data["stopped"] = job.stopped
                self._ok(data)
            elif path == "/api/settings":
                self._ok(update_settings(payload))
            elif path == "/api/pick-folder":
                self.server.pickers += 1
                try:
                    self._ok({"path": pick_folder(payload.get("initial") or "")})
                finally:
                    self.server.pickers -= 1
                    self.server.last_request = time.monotonic()
            elif path == "/api/open":
                open_path(payload.get("path") or "", bool(payload.get("reveal")))
                self._ok({})
            elif path == "/api/quit":
                self._ok({})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._error("not found", 404)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._error(exc)
        except Exception as exc:
            log("POST %s failed: %s\n%s" % (path, exc, traceback.format_exc()))
            self._error("操作失败：%s" % exc, 500)


class TidyServer(ThreadingHTTPServer):
    daemon_threads = False
    pickers = 0

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(30)
        return conn, address
    # On Windows SO_REUSEADDR lets a second process bind the same port silently.
    allow_reuse_address = os.name != "nt"


def profile_id():
    locations = (norm(USER_DESKTOP), norm(DATA_DIR))
    return hashlib.blake2s(repr(locations).encode("utf8"), digest_size=12).hexdigest()


def already_running(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=.4)
    try:
        conn.request("GET", "/api/health")
        data = json.loads(conn.getresponse().read(1024))
        return (data.get("app") == APP_ID and data.get("version") == VERSION
                and data.get("profile") == profile_id())
    except Exception:
        return False
    finally:
        conn.close()


def stop_when_idle(server, timeout=180):
    # Only a browser-launched service has this deadline. Never interrupt a running transfer.
    while not server.finished.wait(min(15, timeout / 3)):
        if time.monotonic() - server.last_request < timeout:
            continue
        with ACTION_LOCK:
            if time.monotonic() - server.last_request >= timeout and not server.pickers:
                server.shutdown()
                return


def main():
    global DATA_DIR, SETTINGS_FILE, HISTORY_FILE, LOG_FILE, USER_DESKTOP, PUBLIC_DESKTOP

    parser = argparse.ArgumentParser(description="Desktop Tidy")
    parser.add_argument("--port", type=int, default=17650)
    parser.add_argument("--desktop", default="")
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if os.name != "nt":
        print("Desktop Tidy currently supports Windows only.")
        return 1

    USER_DESKTOP = os.path.abspath(args.desktop) if args.desktop else shell_folder(CSIDL_DESKTOP)
    PUBLIC_DESKTOP = "" if args.desktop else shell_folder(CSIDL_COMMON_DESKTOPDIRECTORY)
    if not USER_DESKTOP or not os.path.isdir(USER_DESKTOP):
        raise SystemExit("找不到桌面文件夹")
    DATA_DIR = os.path.abspath(args.data_dir) if args.data_dir else default_data_dir(args.desktop)
    ensure_dir(DATA_DIR)
    SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
    HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
    LOG_FILE = os.path.join(DATA_DIR, "app.log")
    try:
        if os.path.getsize(LOG_FILE) > 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".old")
    except OSError:
        pass

    def reuse_running(candidate):
        url = "http://127.0.0.1:%d/" % candidate
        log("already running, opening " + url)
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    # A second port using the same data directory must not replay a live journal.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    lock = kernel.CreateMutexW(None, False, "Local\\DesktopTidyCenter-" + profile_key(DATA_DIR))
    if not lock:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        for _ in range(15):
            endpoint = load_json(os.path.join(DATA_DIR, "endpoint.json"), {})
            candidate = endpoint.get("port") if isinstance(endpoint, dict) else None
            if isinstance(candidate, int) and 0 < candidate < 65536 and already_running(candidate):
                return reuse_running(candidate)
            time.sleep(.10)
        raise RuntimeError("同一数据目录已有服务，请确认桌面路径或选择其他数据目录")

    server = None
    port = args.port
    for candidate in range(args.port, args.port + 10):
        try:
            server = TidyServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            if already_running(candidate):
                return reuse_running(candidate)
    if server is None:
        raise SystemExit("没有可用端口")

    url = "http://127.0.0.1:%d/" % port
    log("Desktop Tidy %s serving %s (desktop=%s)" % (VERSION, url, USER_DESKTOP))
    save_json(os.path.join(DATA_DIR, "endpoint.json"), {"port": port})
    server.idle_exit = not args.no_browser
    server.last_request = time.monotonic()
    server.finished = threading.Event()
    if server.idle_exit:
        threading.Thread(target=stop_when_idle, args=(server,), daemon=True).start()
        threading.Timer(0.15, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.finished.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        log("fatal: %s\n%s" % (exc, traceback.format_exc()))
        try:
            ctypes.windll.user32.MessageBoxW(None, "启动失败：\n%s" % exc, "桌面整理", 0x10)
        except Exception:
            pass
        sys.exit(1)
