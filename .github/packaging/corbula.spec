# -*- mode: python ; coding: utf-8 -*-
"""Shared PyInstaller spec: Windows (onefile portable / onedir setup), macOS .app, Linux onedir.

Set ``CORBULA_WIN_BUNDLE=onedir`` on Windows to produce ``dist/Corbula/`` for
the Inno Setup installer; defaults to ``onefile`` (portable ``dist/Corbula.exe``).

The runtime behaviour of the bundled app must match a source run exactly:
``cryptg`` (dynamic Telethon import — streaming speed), the dynamic uvicorn /
keyring / pystray / pywebview backends, and the lazy mount drivers are all
collected explicitly. ffmpeg/ffprobe and VLC stay external on PATH, unchanged.
"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

PKG_DIR = Path(SPECPATH).resolve()  # noqa: F821 (SPECPATH injected by PyInstaller)
ROOT = PKG_DIR.parent.parent  # .github/packaging -> repo root
APP_NAME = "Corbula"
IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

sys.path.insert(0, str(ROOT / "src"))
from corbula import __version__  # noqa: E402

datas = [(str(ROOT / "src" / "corbula" / "ui"), "corbula/ui")]
binaries = []
hiddenimports = [
    "cryptg",  # Telethon imports it dynamically; without it streaming crawls
    "aiosqlite",
    "sqlalchemy.dialects.sqlite.aiosqlite",
]
hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("keyring.backends")
hiddenimports += collect_submodules("pystray")

pkg_datas, pkg_binaries, pkg_hidden = collect_all("webview")
datas += pkg_datas
binaries += pkg_binaries
hiddenimports += pkg_hidden

pkg_datas, pkg_binaries, pkg_hidden = collect_all("cryptography")
datas += pkg_datas
binaries += pkg_binaries
hiddenimports += pkg_hidden

if IS_WINDOWS:
    pkg_datas, pkg_binaries, pkg_hidden = collect_all("winfspy")
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden
else:
    hiddenimports += ["fuse"]  # fusepy; the FUSE driver itself stays a host install


# Host-provided system library directories. Any binary PyInstaller pulled from
# here belongs to the host GTK / GLib / WebKit / GStreamer / Mesa-GL stack (or a
# transitive dependency of it — libsoup, nghttp2, ssl, icu, …) and must NOT be
# bundled: an older bundled copy shadows the host's on the loader path and
# breaks the AppIndicator typelib (GLib symbol skew), libsoup/nghttp2 symbol
# resolution, and GPU/EGL init on newer targets (e.g. Ubuntu 24.04). The .deb
# Depends guarantees the host provides them. App wheels (cryptg, Pillow, …) keep
# their own libraries, which live under site-packages, not these system dirs.
# `/usr/local` covers non-distro stacks a build host may leak in (e.g. FSL,
# conda), whose stale GLib/cairo would otherwise poison a local build.
_SYSTEM_LIB_DIRS = ("/usr/lib/", "/lib/", "/usr/local/")


def _is_host_lib(entry: tuple) -> bool:
    src = entry[1]
    if not src:
        return False
    return os.path.realpath(src).startswith(_SYSTEM_LIB_DIRS)


_ico = PKG_DIR / "corbula.ico"
_icns = PKG_DIR / "corbula.icns"

a = Analysis(
    [str(PKG_DIR / "launch.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["alembic", "pytest", "black", "mypy", "ruff"],
    noarchive=False,
)

if not IS_WINDOWS and not IS_MACOS:
    a.binaries = [b for b in a.binaries if not _is_host_lib(b)]
    # The GIO / GdkPixbuf runtime hooks point GIO_MODULE_DIR /
    # GDK_PIXBUF_MODULE_FILE at bundled module caches whose modules are host
    # libs (stripped above). Left in, they unload the host's own GIO modules
    # (glib-networking -> WebKit TLS) and pixbuf loaders, so drop the hooks
    # and the stale caches and let the host stack use its defaults.
    _dropped_rthooks = ("pyi_rth_gio", "pyi_rth_gdkpixbuf")
    a.scripts = [s for s in a.scripts if s[0] not in _dropped_rthooks]
    _stale_data_prefixes = ("gio_modules/", "lib/gdk-pixbuf/")
    a.datas = [d for d in a.datas if not d[0].startswith(_stale_data_prefixes)]

pyz = PYZ(a.pure)

if IS_WINDOWS:
    win_bundle = os.environ.get("CORBULA_WIN_BUNDLE", "onefile").strip().lower()
    if win_bundle not in {"onefile", "onedir"}:
        raise ValueError("CORBULA_WIN_BUNDLE must be 'onefile' or 'onedir'")
    if win_bundle == "onefile":
        exe = EXE(
            pyz,
            a.scripts,
            a.binaries,
            a.datas,
            name=APP_NAME,
            console=False,
            icon=str(_ico) if _ico.exists() else None,
            upx=False,
        )
    else:
        exe = EXE(
            pyz,
            a.scripts,
            exclude_binaries=True,
            name=APP_NAME,
            console=False,
            icon=str(_ico) if _ico.exists() else None,
            upx=False,
        )
        coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME, upx=False)
else:
    exe = EXE(
        pyz,
        a.scripts,
        exclude_binaries=True,
        name="corbula",
        console=False,
        icon=str(_icns) if IS_MACOS and _icns.exists() else None,
        upx=False,
    )
    coll = COLLECT(exe, a.binaries, a.datas, name="corbula", upx=False)
    if IS_MACOS:
        app = BUNDLE(
            coll,
            name=f"{APP_NAME}.app",
            icon=str(_icns) if _icns.exists() else None,
            bundle_identifier="dev.corbula.app",
            info_plist={
                "CFBundleShortVersionString": __version__,
                "NSHighResolutionCapable": True,
            },
        )
