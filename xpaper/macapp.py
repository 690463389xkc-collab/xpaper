"""Build XPaper.app for macOS: a small native window (``macapp.swift``) that shows the
library and runs the server for as long as it is open. Needs Apple's command line
developer tools. The icon is drawn here in pure Python, so there are no binary assets.
"""
from __future__ import annotations

import math
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from . import __version__, store

BUNDLE_ID = "local.xpaper.app"
PORT = 3778
SWIFT_SOURCE = Path(__file__).with_name("macapp.swift")
PAPER = (255, 255, 255)
INK = (40, 40, 40)
ACCENT = (31, 95, 208)
# Text lines on the page, in a 1024 canvas: (left, right, centre y, colour)
BARS = [(300, 724, 372, ACCENT), (300, 724, 512, INK), (300, 600, 652, INK)]
BAR_HALF = 30.0


def _render(size: int) -> bytes:
    """RGBA pixels of the icon: a white rounded square with three lines of 'text'."""
    scale = size / 1024
    half, radius = 412.0, 186.0          # macOS icon body inside a 1024 canvas
    inner = half - radius
    pixels = bytearray(size * size * 4)
    for y in range(size):
        py = (y + 0.5) / scale
        dy = abs(py - 512) - inner
        for x in range(size):
            px = (x + 0.5) / scale
            dx = abs(px - 512) - inner
            if dx <= 0 and dy <= 0:
                edge = max(dx, dy) - radius
            else:
                edge = math.hypot(max(dx, 0.0), max(dy, 0.0)) - radius
            alpha = min(max(0.5 - edge * scale, 0.0), 1.0)
            if alpha <= 0:
                continue
            colour = PAPER
            border = min(max(0.5 - (abs(edge + 7) - 7) * scale, 0.0), 1.0)   # a hairline rim so white reads on white
            colour = tuple(round(c + (214 - c) * border) for c in colour)
            for left, right, centre, ink in BARS:
                nearest = math.hypot(px - min(max(px, left), right), py - centre)
                cover = min(max(0.5 - (nearest - BAR_HALF) * scale, 0.0), 1.0)
                if cover > 0:
                    colour = tuple(round(c + (i - c) * cover) for c, i in zip(colour, ink))
            offset = (y * size + x) * 4
            pixels[offset:offset + 3] = bytes(colour)
            pixels[offset + 3] = round(alpha * 255)
    return bytes(pixels)


def _png(size: int, pixels: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = size * 4
    raw = b"".join(b"\x00" + pixels[y * row:(y + 1) * row] for y in range(size))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _icns() -> bytes:
    entries = b""
    for kind, size in ((b"ic07", 128), (b"ic08", 256), (b"ic09", 512)):
        png = _png(size, _render(size))
        entries += kind + struct.pack(">I", len(png) + 8) + png
    return b"icns" + struct.pack(">I", len(entries) + 8) + entries


def _is_ours(app: Path) -> bool:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as handle:
            return plistlib.load(handle).get("CFBundleIdentifier") == BUNDLE_ID
    except (OSError, plistlib.InvalidFileException):
        return False


def _swiftc():
    try:
        if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
            return None
        found = subprocess.run(["xcrun", "-f", "swiftc"], capture_output=True, text=True)
    except OSError:
        return None
    return found.stdout.strip() if found.returncode == 0 and found.stdout.strip() else None


def install(command: list, directory=None) -> Path:
    """Create XPaper.app in ``directory`` (default: /Applications, else ~/Applications)."""
    if sys.platform != "darwin":
        raise store.XPaperError("install-app only works on macOS")
    swiftc = _swiftc()
    if not swiftc:
        raise store.XPaperError("需要 Apple 的命令行开发者工具，请先运行：xcode-select --install")

    if directory:
        folder = Path(directory).expanduser()
    else:
        folder = Path("/Applications")
        if not os.access(folder, os.W_OK):
            folder = Path.home() / "Applications"
    folder.mkdir(parents=True, exist_ok=True)
    app = folder / "XPaper.app"
    if app.exists() and not _is_ours(app):
        raise store.XPaperError(f"{app} 已存在，而且不是 xpaper 生成的，没有改动它")

    reason = "XPaper 需要读取这个文件夹里的 PDF，才能把它们列进文献库。"
    plist = {
        "CFBundleName": "XPaper",
        "CFBundleDisplayName": "XPaper",
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleExecutable": "XPaper",
        "CFBundleIconFile": "XPaper",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": __version__,
        "CFBundleVersion": __version__,
        "NSPrincipalClass": "NSApplication",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        "LSApplicationCategoryType": "public.app-category.productivity",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},   # the page is http://localhost
        "NSDesktopFolderUsageDescription": reason,
        "NSDocumentsFolderUsageDescription": reason,
        "NSDownloadsFolderUsageDescription": reason,
        "NSRemovableVolumesUsageDescription": "全盘扫描时，XPaper 会在移动硬盘和 U 盘里查找文献 PDF。",
        "NSNetworkVolumesUsageDescription": "全盘扫描时，XPaper 会在连接的网络磁盘里查找文献 PDF。",
        "XPaperCommand": [str(part) for part in command],
        "XPaperPort": PORT,
    }

    # Build next to the destination first, so a failed build never destroys a working app.
    with tempfile.TemporaryDirectory(prefix=".xpaper-build-", dir=folder) as scratch:
        scratch = Path(scratch)
        built = scratch / "XPaper.app"
        contents = built / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Resources").mkdir()
        with open(contents / "Info.plist", "wb") as handle:
            plistlib.dump(plist, handle)
        (contents / "Resources" / "XPaper.icns").write_bytes(_icns())

        binary = contents / "MacOS" / "XPaper"
        result = subprocess.run(
            ["xcrun", swiftc, "-O", "-swift-version", "5", "-module-cache-path", str(scratch / "module-cache"),
             "-o", str(binary), str(SWIFT_SOURCE)], capture_output=True, text=True)
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-12:])
            raise store.XPaperError(f"could not compile the macOS app:\n{tail}")
        binary.chmod(0o755)
        subprocess.run(["codesign", "--force", "--sign", "-", str(built)], capture_output=True)

        if app.exists():
            shutil.rmtree(app)
        built.rename(app)
    return app
