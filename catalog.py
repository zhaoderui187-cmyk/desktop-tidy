"""Lightweight shared desktop catalogue. No HTTP service or document parser imports."""
import ctypes
import os
import re

CSIDL_DESKTOP = 0x0000
CSIDL_COMMON_DESKTOPDIRECTORY = 0x0019
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
IGNORED_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}

def profile_key(path):
    import hashlib
    return hashlib.blake2s(os.path.normcase(os.path.abspath(path)).encode("utf8"),
                           digest_size=10).hexdigest()


def default_data_dir(custom_root=""):
    home = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    base = os.path.join(home, "DesktopTidy")
    return os.path.join(base, "Profiles", profile_key(custom_root)) if custom_root else base


def shell_folder(csidl):
    if os.name != "nt":
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0:
            return buf.value
    except Exception:
        pass
    return ""


# category key, badge text, gradient top, gradient bottom, extensions
CATS = [
    ("PDF", "PDF", "#FF8B8B", "#E5484D", {"pdf"}),
    ("PPT", "PPT", "#FFC46B", "#F97316", {"ppt", "pptx", "pptm", "pps", "ppsx", "potx", "dps", "odp", "key"}),
    ("Word", "DOC", "#82B8FF", "#2F6FEB", {"doc", "docx", "wps", "rtf", "odt", "docm", "dot", "dotx", "pages"}),
    ("Excel", "XLS", "#63D9A4", "#16A34A", {"xls", "xlsx", "csv", "tsv", "et", "ods", "xlsm", "xlsb", "xltx", "numbers"}),
    ("图片", "IMG", "#FF9BCF", "#E5489A", {"png", "jpg", "jpeg", "gif", "bmp", "webp", "ico", "heic",
                                           "tif", "tiff", "psd", "ai", "svg", "raw", "cr2", "nef", "heif", "avif", "jxl", "dng", "arw", "jfif", "apng"}),
    ("视频", "VID", "#C6AAFF", "#7C5CFF", {"mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v",
                                           "mpg", "mpeg", "mts", "m2ts", "rmvb", "3gp", "mxf"}),
    ("音频", "AUD", "#5FE3D3", "#0D9488", {"mp3", "wav", "flac", "aac", "ogg", "m4a", "wma", "ape",
                                           "opus", "mid", "midi", "aif", "aiff", "alac", "amr"}),
    ("压缩包", "ZIP", "#FFDD7A", "#EAB308", {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso",
                                             "cab", "tgz", "zst", "gzip", "tbz2", "txz", "wim", "lz4"}),
    ("安装包", "EXE", "#FFB07A", "#EA580C", {"exe", "msi", "msix", "appx", "dmg", "pkg", "apk", "msixbundle", "appxbundle", "appinstaller", "msu"}),
    ("代码", "CODE", "#7DE2F7", "#0891B2", {"py", "js", "ts", "jsx", "tsx", "html", "htm", "css", "scss",
                                            "json", "xml", "yaml", "yml", "toml", "ini", "java", "c", "cpp",
                                            "h", "hpp", "cs", "go", "rs", "php", "sql", "sh", "bat", "cmd",
                                            "ps1", "vue", "svelte", "ipynb", "pyw", "lua", "kt", "swift", "dart", "r", "rb", "m", "mjs", "cjs", "gradle", "csproj", "sln", "cfg", "vbs"}),
    ("文本", "TXT", "#B8C2D6", "#64748B", {"txt", "md", "markdown", "log", "rst", "tex", "nfo"}),
    ("电子书", "BOOK", "#E2B8FF", "#9333EA", {"epub", "mobi", "azw3", "azw", "chm", "cbz", "cbr"}),
    ("OFD", "OFD", "#FF9075", "#DC5042", {"ofd"}),
    ("思维导图", "MAP", "#71C9FB", "#365BCE", {"xmind", "mind", "mm", "mmap", "drawio", "vsdx"}),
    ("设计图纸", "CAD", "#8D9AFF", "#5850CA", {"dwg", "dxf", "sketch", "fig", "indd", "cdr", "eps"}),
    ("三维模型", "3D", "#75D9DB", "#0C898F", {"blend", "obj", "stl", "fbx", "3ds", "glb", "gltf", "ply", "pcd", "las", "laz", "step", "stp", "usdz", "3mf"}),
    ("数据", "DATA", "#82CCEC", "#147AAB", {"db", "sqlite", "sqlite3", "parquet", "npy", "npz", "mat", "h5", "hdf5", "pt", "pth", "safetensors"}),
    ("邮件", "MAIL", "#97AEFF", "#4873C9", {"eml", "msg", "mbox"}),
    ("字体", "Aa", "#CBA2FB", "#7253BA", {"ttf", "otf", "ttc", "woff", "woff2"}),
    ("快捷方式", "LNK", "#FFE680", "#D9A400", {"lnk", "url", "website"}),
    ("文件夹", "DIR", "#FFD36D", "#E99E25", set()),
    ("其他", "FILE", "#B0BCCF", "#64748B", set()),
]
EXT_CAT = {ext: key for key, _, _, _, exts in CATS for ext in exts}
DETAIL_NAMES = [name for name, *_ in CATS if name != "文件夹"]
DOCUMENTS = {"Word", "Excel", "PPT", "PDF", "OFD", "电子书", "文本", "思维导图", "邮件"}
# FILE_ATTRIBUTE_OFFLINE, RECALL_ON_OPEN, RECALL_ON_DATA_ACCESS.
CLOUD_ONLY = 0x1000 | 0x40000 | 0x400000
IN_PROGRESS = {"crdownload", "part", "download", "partial", "opdownload", "tmp"}


def rule_map(value, strict=False):
    """Map user-defined extensions only to built-in names, never to arbitrary paths."""
    if not isinstance(value, dict) or len(value) > 128:
        if strict:
            raise ValueError("最多可设 128 条格式规则")
        return {}
    rules = {}
    for raw, category in value.items():
        ext = raw.strip().lower().lstrip(".")
        if (not re.fullmatch(r"[a-z0-9_+-]{1,24}", ext)
                or category not in DETAIL_NAMES or category == "快捷方式"
                or EXT_CAT.get(ext) in ("快捷方式", "安装包") or ext in IN_PROGRESS):
            if strict:
                raise ValueError("格式规则无效，安装包、下载临时文件和快捷方式不能改类")
            continue
        rules[ext] = category
    return rules


def broad(detail):
    return "文档" if detail in DOCUMENTS else detail


def classify(path, ext, attrs=0):
    """Prefer the extension. Never hydrate cloud placeholders just to guess a type."""
    if ext in EXT_CAT:
        return EXT_CAT[ext]
    if attrs & CLOUD_ONLY or ext in IN_PROGRESS:
        return "其他"
    try:
        with open(path, "rb") as file:
            head = file.read(64)
    except OSError:
        return "其他"
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"BM", b"II*\x00", b"MM\x00*")):
        return "图片"
    if head[:4] == b"RIFF":
        return {b"WEBP": "图片", b"WAVE": "音频", b"AVI ": "视频"}.get(head[8:12], "其他")
    if head.lstrip().startswith(b"%PDF"):
        return "PDF"
    if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"fLaC", b"OggS")):
        return "音频"
    if head[4:8] == b"ftyp":
        if head[8:12] in (b"avif", b"heic", b"heix", b"mif1"):
            return "图片"
        return "音频" if head[8:12] in (b"M4A ", b"M4B ") else "视频"
    if head.startswith((b"PK\x03\x04", b"Rar!", b"7z\xbc\xaf", b"\x1f\x8b", b"\xfd7zXZ")):
        return "压缩包"
    if head.startswith(b"SQLite format 3"):
        return "数据"
    if head.startswith(b"MZ"):
        return "安装包"
    return "其他"


def scan_desktop(desktop, public="", cache=None, rules=None):
    """Return a read-only snapshot. Reuse type guesses only while metadata matches."""
    groups = {key: [] for key, *_ in CATS}
    fresh = {}
    for root in dict.fromkeys((desktop, public)):
        if not root:
            continue
        try:
            iterator = os.scandir(root)
        except OSError:
            if root == desktop:
                raise
            continue
        with iterator:
            for entry in iterator:
                try:
                    name = entry.name
                    if name.lower() in IGNORED_NAMES:
                        continue
                    st = entry.stat(follow_symlinks=False)
                    attrs = getattr(st, "st_file_attributes", 0)
                    if attrs & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM):
                        continue
                    folder = entry.is_dir(follow_symlinks=False)
                    if not folder and not entry.is_file(follow_symlinks=False):
                        continue
                    ext = "" if folder else os.path.splitext(name)[1].lower().lstrip(".")
                    sig = (entry.path, st.st_size, st.st_mtime_ns, attrs)
                    if folder:
                        key = "文件夹"
                    elif rules and ext in rules:
                        key = rules[ext]
                    elif ext in EXT_CAT:
                        key = EXT_CAT[ext]
                    else:
                        key = (cache or {}).get(sig) or classify(entry.path, ext, attrs)
                        fresh[sig] = key
                    groups[key].append(dict(name=name, path=entry.path, ext=ext, folder=folder,
                                            size=0 if folder else st.st_size, mtime=int(st.st_mtime),
                                            sig=sig, public=(root != desktop), detail=key))
                except OSError:
                    continue
    if cache is not None:
        cache.clear()
        cache.update(fresh)
    for files in groups.values():
        files.sort(key=lambda f: f["name"].casefold())
    return groups


def group_signature(groups):
    return tuple(
        (key, tuple(f["sig"] for f in groups[key]))
        for key in sorted(groups)
        if groups[key]
    )
