"""Build a self-contained Windows x64 folder and ZIP. No pip packages are required."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app
import widget

PYTHON = "3.13.17"
URL = f"https://www.python.org/ftp/python/{PYTHON}/python-{PYTHON}-embed-amd64.zip"
SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"


def make_icon(dest):
    widget.gdiplus_start()
    images = []
    for n in (16, 24, 32, 48, 64, 128, 256):
        image = widget.app_icon(n)
        png = dest.with_suffix(".png")
        if widget.save_png(image, str(png)):
            raise RuntimeError("PNG save failed")
        image.dispose()
        images.append((n, png.read_bytes()))
    with dest.open("wb") as file:
        file.write(struct.pack("<HHH", 0, 1, len(images)))
        offset = 6 + 16 * len(images)
        for size, raw in images:
            file.write(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(raw), offset))
            offset += len(raw)
        for _, raw in images:
            file.write(raw)


def build():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, help="Official embeddable ZIP for an offline build")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(exist_ok=True, parents=True)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        archive = args.runtime
        if not archive:
            archive = tmp / "embed.zip"
            with urllib.request.urlopen(URL, timeout=120) as src, archive.open("wb") as dest:
                shutil.copyfileobj(src, dest)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
            raise RuntimeError("Python runtime checksum mismatch. Nothing extracted.")
        home = tmp / "DesktopTidy"
        runtime = home / "runtime"
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(runtime)
        for file in ("app.py", "widget.py", "catalog.py", "desktop_watch.py", "duplicates.py",
                     "transfers.py", "win_shell.py"):
            shutil.copy2(ROOT / file, runtime / file)
        shutil.copytree(ROOT / "web", runtime / "web")
        shutil.copy2(ROOT / "README.md", home / "README.md")
        for name in ("widget.png", "screenshot.png"):
            (home / "docs").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "docs" / name, home / "docs" / name)
        icon = tmp / "tidy.ico"
        make_icon(icon)
        for symbol, exe in (("WIDGET", "桌面整理.exe"), ("CENTER", "整理中心.exe")):
            subprocess.run([str(compiler), "/nologo", "/target:winexe", "/optimize+", "/codepage:65001",
                            "/reference:System.Windows.Forms.dll", "/define:" + symbol, "/win32icon:" + str(icon),
                            "/out:" + str(home / exe), str(ROOT / "tools/Launcher.cs")], check=True)
        subprocess.run([str(runtime / "python.exe"), "-B", "-X", "utf8", "-c",
                        "import widget, app, win_shell, duplicates; widget.gdiplus_start(); print(app.VERSION)"],
                       cwd=runtime, check=True)
        package = out / ("DesktopTidy-" + app.VERSION + "-win64.zip")
        with zipfile.ZipFile(tmp / "release.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(home.rglob("*")):
                if path.is_file():
                    zf.write(path, path.relative_to(tmp))
        shutil.copy2(tmp / "release.zip", package)
        shutil.copytree(home, out / "DesktopTidy", dirs_exist_ok=True)
        print(package, package.stat().st_size, "bytes", hashlib.sha256(package.read_bytes()).hexdigest())


if __name__ == "__main__":
    build()
