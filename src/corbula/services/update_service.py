"""GitHub Release update checker, verified installer downloader, and post-shutdown handoff.

Security & Mount Safety invariants:
- Talks only to GitHub HTTPS endpoints on an explicit host allowlist (never Telegram).
- Enforces HTTPS on initial requests and every HTTP redirect.
- Requires a verified SHA-256 digest (from GitHub asset metadata and/or ``SHA256SUMS.txt``)
  before staging any executable installer; portable builds and unverified releases only
  surface a notification + validated GitHub Release link.
- Never force-kills Corbula: staged installers are spawned strictly *after* the launcher
  completes graceful shutdown (drive unmount, sync flush, DB close, PID lock release).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import importlib
import json
import logging
import os
import platform as sys_platform
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

from .. import __version__
from ..config import Settings, get_settings

logger = logging.getLogger(__name__)

GITHUB_REPO = "marcotag93/Corbula"
GITHUB_LATEST_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
ALLOWED_RELEASE_PREFIX = f"/{GITHUB_REPO}/releases"

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

CHECK_TTL_SECONDS = 6 * 3600.0
HTTP_TIMEOUT_SECONDS = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
MAX_METADATA_BYTES = 1 * 1024 * 1024
MAX_CHECKSUMS_BYTES = 64 * 1024
MAX_ASSET_BYTES = 300 * 1024 * 1024
MAX_RELEASE_NOTES_CHARS = 4000
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_REDIRECTS = 5
_ASCII_CONTROL_FLOOR = 0x20
_CHECKSUMS_ASSET_NAME = "SHA256SUMS.txt"
_CANCEL_WAIT_SECONDS = 1.0
_INNO_UNINSTALL_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    r"\{B4A8D3C2-7F1E-4A92-9C6E-8E2D5A1F4B73}_is1"
)
_WINDOWS_SUPPORTED_ARCHS = frozenset({"amd64", "x86_64", "arm64", "aarch64"})
_MACOS_SUPPORTED_ARCHS = frozenset({"arm64", "aarch64"})
_LINUX_SUPPORTED_ARCHS = frozenset({"x86_64", "amd64"})
_T = TypeVar("_T")

DownloadFileFn = Callable[
    [str, Path, str, threading.Event, Callable[[int, int], None]],
    Path,
]

_MACOS_APPLY_SCRIPT = (
    'pid="$1"; dmg="$2"; app="$3"; '
    'i=0; while [ $i -lt 75 ]; do kill -0 "$pid" 2>/dev/null || break; '
    "sleep 0.2; i=$((i+1)); done; "
    'if kill -0 "$pid" 2>/dev/null; then exit 1; fi; '
    "mnt=$(mktemp -d /tmp/corbula-upd-XXXXXX) || exit 1; "
    'staged=""; '
    "cleanup() { "
    'if [ -n "$staged" ]; then rm -rf "$staged" 2>/dev/null || true; fi; '
    'hdiutil detach "$mnt" -quiet >/dev/null 2>&1 '
    '|| hdiutil detach "$mnt" -force -quiet >/dev/null 2>&1 || true; '
    'rmdir "$mnt" >/dev/null 2>&1 || true; }; '
    "trap cleanup EXIT; "
    'hdiutil attach -nobrowse -readonly -mountpoint "$mnt" "$dmg" >/dev/null 2>&1 || exit 1; '
    'parent=$(dirname "$app"); base=$(basename "$app"); '
    'staged="$parent/.$base.new.$$"; backup="$parent/.$base.old.$$"; '
    'rm -rf "$staged" "$backup"; '
    'if [ -d "$mnt/Corbula.app" ]; then ditto "$mnt/Corbula.app" "$staged" || exit 1; '
    'elif [ -d "$mnt/Contents" ]; then '
    'mkdir -p "$staged" && ditto "$mnt/Contents" "$staged/Contents" || exit 1; '
    "else exit 1; fi; "
    'mv "$app" "$backup" || exit 1; '
    'if mv "$staged" "$app"; then staged=""; rm -rf "$backup"; '
    'else mv "$backup" "$app"; exit 1; fi; '
    'open -n "$app" >/dev/null 2>&1 || true'
)

_LINUX_DEB_APPLY_SCRIPT = (
    'pid="$1"; deb="$2"; bin="$3"; '
    'i=0; while [ $i -lt 75 ]; do kill -0 "$pid" 2>/dev/null || break; '
    "sleep 0.2; i=$((i+1)); done; "
    'if kill -0 "$pid" 2>/dev/null; then exit 1; fi; '
    "if pkexec apt-get install -y "
    "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
    '"$deb"; then '
    '"$bin" >/dev/null 2>&1 & '
    "fi"
)


class InstallKind(StrEnum):
    WINDOWS_SETUP = "windows_setup"
    WINDOWS_PORTABLE = "windows_portable"
    MACOS_APP = "macos_app"
    LINUX_DEB = "linux_deb"
    LINUX_APPIMAGE = "linux_appimage"
    SOURCE = "source"
    UNKNOWN = "unknown"


class UpdateState(StrEnum):
    IDLE = "idle"
    CHECKING = "checking"
    UP_TO_DATE = "up_to_date"
    AVAILABLE = "available"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    READY_TO_RESTART = "ready_to_restart"
    ERROR = "error"


class UpdateError(RuntimeError):
    """Base error for update check/download failures."""


class UpdateConflictError(UpdateError):
    """Raised when an update action conflicts with active state (HTTP 409)."""


class UpdateIntegrityError(UpdateError):
    """Raised when a downloaded release artifact fails origin or SHA-256 verification."""


class UpdateCancelledError(UpdateError):
    """Raised when an in-flight update download is cancelled by the user."""


@dataclass(slots=True, frozen=True)
class InstallInfo:
    kind: InstallKind
    can_auto_update: bool
    reason: str
    install_dir: Path | None = None
    executable: Path | None = None


@dataclass(slots=True, frozen=True)
class ReleaseAsset:
    name: str
    download_url: str
    size: int
    sha256: str | None = None


@dataclass(slots=True, frozen=True)
class ReleaseInfo:
    tag_name: str
    version: str
    html_url: str
    notes: str
    published_at: str | None
    asset: ReleaseAsset | None
    checksums_asset: ReleaseAsset | None


@dataclass(slots=True, frozen=True)
class PendingUpdate:
    kind: InstallKind
    version: str
    installer_path: Path
    install_dir: Path | None
    executable: Path | None
    sha256: str | None = None
    pid_file: Path | None = None


@dataclass(slots=True, frozen=True)
class UpdateStatus:
    state: UpdateState
    current_version: str
    install_kind: InstallKind
    can_auto_update: bool
    can_auto_update_reason: str
    update_available: bool = False
    latest_version: str | None = None
    release_url: str = GITHUB_RELEASES_PAGE_URL
    release_notes: str = ""
    asset_name: str | None = None
    asset_size: int | None = None
    has_checksum: bool = False
    downloaded_bytes: int = 0
    total_bytes: int = 0
    error: str | None = None
    checked_at_iso: str | None = None


def parse_version(raw: str | None) -> tuple[int, int, int] | None:
    """Parse strict ``v?MAJOR.MINOR.PATCH`` version strings."""
    if not raw or not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(latest: str | None, current: str | None) -> bool:
    latest_t = parse_version(latest)
    current_t = parse_version(current)
    return latest_t is not None and current_t is not None and latest_t > current_t


def _is_safe_asset_name(name: str) -> bool:
    return (
        bool(name)
        and name not in (".", "..")
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and bool(_SAFE_ASSET_NAME_RE.match(name))
    )


def validate_release_url(url: str | None) -> str:
    """Return ``url`` only if it targets this repo's GitHub Releases over HTTPS."""
    if not url or not isinstance(url, str):
        return GITHUB_RELEASES_PAGE_URL
    cleaned = url.strip()
    if any(ch.isspace() or ord(ch) < _ASCII_CONTROL_FLOOR for ch in cleaned):
        return GITHUB_RELEASES_PAGE_URL
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        return GITHUB_RELEASES_PAGE_URL
    path = parsed.path
    if (
        path != ALLOWED_RELEASE_PREFIX and not path.startswith(ALLOWED_RELEASE_PREFIX + "/")
    ) or ".." in path.split("/"):
        return GITHUB_RELEASES_PAGE_URL
    return cleaned


def validate_download_url(url: str) -> str:
    """Enforce HTTPS and explicit GitHub host allowlist on API/asset URLs."""
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < _ASCII_CONTROL_FLOOR for ch in cleaned):
        raise UpdateIntegrityError("Invalid download URL")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host not in ALLOWED_DOWNLOAD_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise UpdateIntegrityError(f"Blocked disallowed update host: {host or '<empty>'}")
    return cleaned


def parse_sha256_digest(raw: object) -> str | None:
    """Extract a lowercase 64-hex SHA-256 digest from ``sha256:<hex>`` or raw hex."""
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if val.startswith("sha256:"):
        val = val[7:].strip()
    return val if _SHA256_HEX_RE.match(val) else None


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``sha256sum`` output into ``{filename: lowercase_hex}``."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:  # noqa: PLR2004
            continue
        digest = parse_sha256_digest(parts[0])
        if digest is None:
            continue
        name = parts[1].lstrip("*").strip()
        if _is_safe_asset_name(name):
            out[name] = digest
    return out


def _is_dir_writable(path: Path) -> bool:
    return path.exists() and os.access(path, os.W_OK)


def _find_macos_app_bundle(executable: Path) -> Path | None:
    for parent in executable.parents:
        if parent.suffix == ".app" and parent.is_dir():
            return parent
    return None


def _detect_windows_install(exe: Path, meipass: Path | None, arch: str) -> InstallInfo:
    exe_dir = exe.parent
    raw_mei = getattr(sys, "_MEIPASS", None) if meipass is None else meipass
    mei_path = Path(raw_mei).resolve() if raw_mei else None
    is_onedir = mei_path is not None and (mei_path == exe_dir or exe_dir in mei_path.parents)
    has_uninstaller = any(exe_dir.glob("unins*.exe")) or (exe_dir / ".corbula-setup").is_file()
    if is_onedir and has_uninstaller:
        if arch and arch not in _WINDOWS_SUPPORTED_ARCHS:
            return InstallInfo(
                kind=InstallKind.WINDOWS_SETUP,
                can_auto_update=False,
                reason="Prebuilt Windows updates are x64 only — download from GitHub.",
                install_dir=exe_dir,
                executable=exe,
            )
        return InstallInfo(
            kind=InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="Installed via Windows Setup — supports in-app updates.",
            install_dir=exe_dir,
            executable=exe,
        )
    return InstallInfo(
        kind=InstallKind.WINDOWS_PORTABLE,
        can_auto_update=False,
        reason="Portable build — download the new release from GitHub.",
        executable=exe,
    )


def _detect_macos_install(exe: Path, is_writable: Callable[[Path], bool], arch: str) -> InstallInfo:
    bundle = _find_macos_app_bundle(exe)
    if bundle is None:
        return InstallInfo(
            kind=InstallKind.UNKNOWN,
            can_auto_update=False,
            reason="Standalone macOS binary — download the new release from GitHub.",
            executable=exe,
        )
    if "AppTranslocation" in str(bundle):
        return InstallInfo(
            kind=InstallKind.MACOS_APP,
            can_auto_update=False,
            reason=(
                "App is running from a translocated volume — "
                "move to Applications or download from GitHub."
            ),
            install_dir=bundle,
            executable=exe,
        )
    if arch and arch not in _MACOS_SUPPORTED_ARCHS:
        return InstallInfo(
            kind=InstallKind.MACOS_APP,
            can_auto_update=False,
            reason=(
                "Prebuilt macOS updates are Apple Silicon (arm64) only — download from GitHub."
            ),
            install_dir=bundle,
            executable=exe,
        )
    if is_writable(bundle.parent) and is_writable(bundle):
        return InstallInfo(
            kind=InstallKind.MACOS_APP,
            can_auto_update=True,
            reason="macOS app bundle — supports in-app updates.",
            install_dir=bundle,
            executable=exe,
        )
    return InstallInfo(
        kind=InstallKind.MACOS_APP,
        can_auto_update=False,
        reason="Application folder is read-only — download the new release from GitHub.",
        install_dir=bundle,
        executable=exe,
    )


def _detect_linux_install(
    exe: Path,
    env_map: Mapping[str, str],
    which: Callable[[str], str | None],
    arch: str,
) -> InstallInfo | None:
    if env_map.get("APPIMAGE"):
        return InstallInfo(
            kind=InstallKind.LINUX_APPIMAGE,
            can_auto_update=False,
            reason="Portable AppImage — download the new release from GitHub.",
            executable=exe,
        )
    if exe.as_posix().startswith("/opt/corbula/"):
        if arch and arch not in _LINUX_SUPPORTED_ARCHS:
            return InstallInfo(
                kind=InstallKind.LINUX_DEB,
                can_auto_update=False,
                reason="Prebuilt .deb updates are x86_64/amd64 only — download from GitHub.",
                install_dir=Path("/opt/corbula"),
                executable=exe,
            )
        if which("pkexec") and which("apt-get"):
            return InstallInfo(
                kind=InstallKind.LINUX_DEB,
                can_auto_update=True,
                reason=(
                    "Installed via .deb package — supports in-app updates "
                    "(prompts for admin password)."
                ),
                install_dir=Path("/opt/corbula"),
                executable=Path("/usr/bin/corbula"),
            )
        return InstallInfo(
            kind=InstallKind.LINUX_DEB,
            can_auto_update=False,
            reason=(
                "Installed via .deb package (pkexec unavailable) — "
                "download the new .deb from GitHub."
            ),
            install_dir=Path("/opt/corbula"),
            executable=exe,
        )
    return None


def detect_install_info(
    *,
    platform: str | None = None,
    machine: str | None = None,
    frozen: bool | None = None,
    executable: Path | None = None,
    meipass: Path | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    is_writable: Callable[[Path], bool] = _is_dir_writable,
) -> InstallInfo:
    """Classify the running distribution to decide in-app update vs portable link."""
    plat = sys.platform if platform is None else platform
    if machine is not None:
        arch = machine.strip().lower()
    elif platform is None or platform == sys.platform:
        arch = sys_platform.machine().strip().lower()
    else:
        arch = ""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    raw_exe = Path(sys.executable if executable is None else executable)
    should_resolve = executable is None or plat == sys.platform or raw_exe.is_absolute()
    exe = raw_exe.resolve() if should_resolve else raw_exe
    env_map = os.environ if env is None else env

    if not is_frozen:
        return InstallInfo(
            kind=InstallKind.SOURCE,
            can_auto_update=False,
            reason="Source checkout — update manually via git or GitHub Releases.",
            executable=exe,
        )
    if plat == "win32":
        return _detect_windows_install(exe, meipass, arch)
    if plat == "darwin":
        return _detect_macos_install(exe, is_writable, arch)
    if plat.startswith("linux"):
        detected = _detect_linux_install(exe, env_map, which, arch)
        if detected is not None:
            return detected
    return InstallInfo(
        kind=InstallKind.UNKNOWN,
        can_auto_update=False,
        reason="Download the new release from GitHub.",
        executable=exe,
    )


def select_release_asset(
    assets: list[ReleaseAsset],
    kind: InstallKind,
    version: str,
) -> ReleaseAsset | None:
    """Pick the release asset matching ``kind`` and ``version``."""
    exact_map = {
        InstallKind.WINDOWS_SETUP: f"Corbula-{version}-windows-x64-setup.exe",
        InstallKind.WINDOWS_PORTABLE: f"Corbula-{version}-windows-x64-portable.exe",
        InstallKind.MACOS_APP: f"Corbula-{version}-macos-arm64.dmg",
        InstallKind.LINUX_DEB: f"Corbula_{version}_amd64.deb",
        InstallKind.LINUX_APPIMAGE: f"Corbula-{version}-x86_64.AppImage",
    }
    suffix_map = {
        InstallKind.WINDOWS_SETUP: "-windows-x64-setup.exe",
        InstallKind.WINDOWS_PORTABLE: "-windows-x64-portable.exe",
        InstallKind.MACOS_APP: "-macos-arm64.dmg",
        InstallKind.LINUX_DEB: "_amd64.deb",
        InstallKind.LINUX_APPIMAGE: "-x86_64.AppImage",
    }
    exact = exact_map.get(kind)
    if exact:
        for asset in assets:
            if asset.name == exact:
                return asset
    suffix = suffix_map.get(kind)
    if suffix:
        for asset in assets:
            if asset.name.lower().startswith("corbula") and asset.name.endswith(suffix):
                return asset
    return None


def _build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs():
        try:
            certifi_mod = importlib.import_module("certifi")
            where_fn = getattr(certifi_mod, "where", None)
            if callable(where_fn):
                ctx.load_verify_locations(cafile=str(where_fn()))
        except Exception:
            logger.debug("certifi fallback unavailable; using default SSL trust store")
    return ctx


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS + host allowlist on every redirect hop."""

    max_redirections = _MAX_REDIRECTS

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_build_ssl_context()),
        _SafeHttpsRedirectHandler(),
    )


def _http_get_bytes(url: str, *, accept: str, max_bytes: int, timeout: float) -> bytes:
    validated = validate_download_url(url)
    req = urllib.request.Request(  # noqa: S310 (HTTPS URL validated against allowlist)
        validated,
        headers={
            "Accept": accept,
            "User-Agent": f"Corbula/{__version__}",
        },
        method="GET",
    )
    opener = _build_opener()
    with opener.open(req, timeout=timeout) as resp:
        status_code = getattr(resp, "status", 200)
        if status_code != 200:  # noqa: PLR2004
            raise UpdateError(f"GitHub returned HTTP {status_code}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpdateIntegrityError("Response exceeded maximum allowed size")
            chunks.append(chunk)
        return b"".join(chunks)


def _fetch_latest_release_json(url: str = GITHUB_LATEST_RELEASE_URL) -> dict[str, Any]:
    raw = _http_get_bytes(
        url,
        accept="application/vnd.github+json",
        max_bytes=MAX_METADATA_BYTES,
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("Malformed JSON from GitHub Releases API") from exc
    if not isinstance(parsed, dict):
        raise UpdateError("Unexpected payload from GitHub Releases API")
    return parsed


def _parse_release_payload(
    payload: dict[str, Any], install_kind: InstallKind
) -> ReleaseInfo | None:
    if payload.get("draft") or payload.get("prerelease"):
        return None
    tag_name = str(payload.get("tag_name") or "").strip()
    parsed_ver = parse_version(tag_name)
    if parsed_ver is None:
        return None
    version = f"{parsed_ver[0]}.{parsed_ver[1]}.{parsed_ver[2]}"
    html_url = validate_release_url(payload.get("html_url"))
    notes = str(payload.get("body") or "").strip()[:MAX_RELEASE_NOTES_CHARS]
    published_raw = payload.get("published_at")
    published_at = str(published_raw) if isinstance(published_raw, str) and published_raw else None

    assets: list[ReleaseAsset] = []
    checksums_asset: ReleaseAsset | None = None
    raw_assets = payload.get("assets")
    if isinstance(raw_assets, list):
        for entry in raw_assets:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            dl_url = str(entry.get("browser_download_url") or "").strip()
            size_val = entry.get("size")
            if not _is_safe_asset_name(name) or not dl_url:
                continue
            try:
                validated_dl = validate_download_url(dl_url)
            except UpdateIntegrityError:
                continue
            size = (
                size_val
                if isinstance(size_val, int) and not isinstance(size_val, bool) and size_val >= 0
                else 0
            )
            asset = ReleaseAsset(
                name=name,
                download_url=validated_dl,
                size=size,
                sha256=parse_sha256_digest(entry.get("digest")),
            )
            if name == _CHECKSUMS_ASSET_NAME:
                checksums_asset = asset
            else:
                assets.append(asset)

    matched = select_release_asset(assets, install_kind, version)
    return ReleaseInfo(
        tag_name=tag_name,
        version=version,
        html_url=html_url,
        notes=notes,
        published_at=published_at,
        asset=matched,
        checksums_asset=checksums_asset,
    )


def _verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    """Stream-hash a regular non-symlink file and verify its SHA-256 digest."""
    digest = parse_sha256_digest(expected_sha256)
    if digest is None or path.is_symlink() or not path.is_file():
        return False
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hmac.compare_digest(hasher.hexdigest().lower(), digest)


def _prepare_updates_dir(parent: Path) -> None:
    if parent.is_symlink():
        raise UpdateIntegrityError("Updates directory must not be a symlink")
    if sys.platform != "win32":
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)
    else:
        parent.mkdir(parents=True, exist_ok=True)


def _stream_response_to_file(
    resp: Any,
    tmp_path: Path,
    cancel_event: threading.Event,
    on_progress: Callable[[int, int], None],
) -> str:
    status_code = getattr(resp, "status", 200)
    if status_code != 200:  # noqa: PLR2004
        raise UpdateError(f"GitHub returned HTTP {status_code}")
    length_hdr = resp.headers.get("Content-Length") if resp.headers else None
    total = int(length_hdr) if (length_hdr and length_hdr.isdigit()) else 0
    if total > MAX_ASSET_BYTES:
        raise UpdateIntegrityError("Release asset exceeds maximum allowed size")
    on_progress(0, total)
    hasher = hashlib.sha256()
    received = 0
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, open_flags, 0o600)
    with os.fdopen(fd, "wb") as out:
        while True:
            if cancel_event.is_set():
                raise UpdateCancelledError("Update download cancelled")
            chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            received += len(chunk)
            if received > MAX_ASSET_BYTES:
                raise UpdateIntegrityError("Release asset exceeded maximum allowed size")
            hasher.update(chunk)
            out.write(chunk)
            on_progress(received, total)
    return hasher.hexdigest().lower()


def _download_asset_verified(
    url: str,
    dest_path: Path,
    expected_sha256: str,
    cancel_event: threading.Event,
    on_progress: Callable[[int, int], None],
) -> Path:
    """Stream ``url`` to a temp file, verify SHA-256, and atomically move to ``dest_path``."""
    validated = validate_download_url(url)
    expected = parse_sha256_digest(expected_sha256)
    if expected is None:
        raise UpdateIntegrityError("Invalid expected SHA-256 digest")
    _prepare_updates_dir(dest_path.parent)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.{time.monotonic_ns()}.part")
    req = urllib.request.Request(  # noqa: S310 (HTTPS URL validated against allowlist)
        validated,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"Corbula/{__version__}",
        },
        method="GET",
    )
    opener = _build_opener()
    try:
        with opener.open(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
            actual = _stream_response_to_file(resp, tmp_path, cancel_event, on_progress)
        if not hmac.compare_digest(actual, expected):
            raise UpdateIntegrityError("SHA-256 verification failed for downloaded installer")
        os.replace(tmp_path, dest_path)
        return dest_path
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _read_inno_install_scope(install_dir: Path) -> bool | None:
    """Return True/False if HKCU/HKLM Inno Uninstall metadata matches ``install_dir``."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return None
    target = str(install_dir.resolve()).lower().rstrip("\\/")
    for hive, is_user in ((winreg.HKEY_CURRENT_USER, True), (winreg.HKEY_LOCAL_MACHINE, False)):
        try:
            with winreg.OpenKey(hive, _INNO_UNINSTALL_SUBKEY) as key:
                raw, _ = winreg.QueryValueEx(key, "InstallLocation")
        except OSError:
            continue
        if isinstance(raw, str) and raw.strip():
            loc = str(Path(raw.strip()).resolve()).lower().rstrip("\\/")
            if loc == target:
                return is_user
    return None


def _is_per_user_windows_dir(install_dir: Path, env: Mapping[str, str] | None = None) -> bool:
    """True when ``install_dir`` is a per-user install (registry or user profile)."""
    if env is None:
        reg_scope = _read_inno_install_scope(install_dir)
        if reg_scope is not None:
            return reg_scope
    env_map = os.environ if env is None else env
    resolved = str(install_dir.resolve()).lower()
    for key in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        raw = env_map.get(key)
        if not raw:
            continue
        base = str(Path(raw).resolve()).lower().rstrip("\\/")
        if resolved == base or resolved.startswith((base + "\\", base + "/")):
            return True
    return False


def build_handoff_command(
    pending: PendingUpdate,
    *,
    current_pid: int,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Build the argv vector that applies ``pending`` after Corbula exits cleanly."""
    if pending.kind is InstallKind.WINDOWS_SETUP:
        if pending.install_dir is None:
            raise UpdateError("Missing Windows install directory for update handoff")
        scope_flag = (
            "/CURRENTUSER" if _is_per_user_windows_dir(pending.install_dir, env) else "/ALLUSERS"
        )
        argv = [
            str(pending.installer_path),
            "/SILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/NOCLOSEAPPLICATIONS",
            scope_flag,
            f"/DIR={pending.install_dir}",
            f"/CORBULA_WAIT_PID={current_pid}",
            "/CORBULA_RELAUNCH=1",
        ]
        if pending.pid_file is not None:
            argv.append(f"/CORBULA_PID_FILE={pending.pid_file}")
        return argv
    if pending.kind is InstallKind.MACOS_APP:
        if pending.install_dir is None:
            raise UpdateError("Missing macOS .app bundle path for update handoff")
        return [
            "/bin/sh",
            "-c",
            _MACOS_APPLY_SCRIPT,
            "--",
            str(current_pid),
            str(pending.installer_path),
            str(pending.install_dir),
        ]
    if pending.kind is InstallKind.LINUX_DEB:
        relaunch = str(pending.executable or "/usr/bin/corbula")
        return [
            "/bin/sh",
            "-c",
            _LINUX_DEB_APPLY_SCRIPT,
            "--",
            str(current_pid),
            str(pending.installer_path),
            relaunch,
        ]
    raise UpdateError(f"In-app update handoff is not supported for {pending.kind.value}")


def _clean_subprocess_env() -> dict[str, str] | None:
    """Strip PyInstaller's ``LD_LIBRARY_PATH`` on frozen Linux before spawning host tools."""
    if not (sys.platform.startswith("linux") and getattr(sys, "frozen", False)):
        return None
    env = dict(os.environ)
    orig = env.get("LD_LIBRARY_PATH_ORIG")
    if orig:
        env["LD_LIBRARY_PATH"] = orig
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def _spawn_update_process(argv: list[str]) -> None:
    """Spawn a detached OS process to apply a verified update after shutdown."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen(  # noqa: S603 (verified installer path + fixed Inno flags)
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    else:
        subprocess.Popen(  # noqa: S603 (fixed /bin/sh helper with verified paths)
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=_clean_subprocess_env(),
        )


async def _run_io_daemon(fn: Callable[..., _T], *args: Any) -> _T:
    """Run blocking network I/O on a daemon thread so shutdown never blocks on stalled sockets."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[_T] = loop.create_future()

    def _worker() -> None:
        try:
            result = fn(*args)
        except BaseException as exc:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_future_exception, fut, exc)
        else:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_future_result, fut, result)

    threading.Thread(target=_worker, name="corbula-update-io", daemon=True).start()
    return await fut


def _set_future_result(fut: asyncio.Future[_T], result: _T) -> None:
    if not fut.done():
        fut.set_result(result)


def _set_future_exception(fut: asyncio.Future[Any], exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


def _open_release_in_browser(url: str) -> bool:
    validated = validate_release_url(url)
    return bool(webbrowser.open(validated, new=2))


class UpdateService:
    """Manages release checks, verified downloads, and post-shutdown handoff."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        current_version: str = __version__,
        install_info: InstallInfo | None = None,
        fetch_release: Callable[[], dict[str, Any]] | None = None,
        fetch_bytes: Callable[[str, str, int, float], bytes] | None = None,
        download_file: DownloadFileFn | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._current_version = current_version
        self._install_info = install_info or detect_install_info()
        self._fetch_release = fetch_release or _fetch_latest_release_json
        self._fetch_bytes = fetch_bytes or (
            lambda url, accept, max_bytes, timeout: _http_get_bytes(
                url, accept=accept, max_bytes=max_bytes, timeout=timeout
            )
        )
        self._download_file = download_file or _download_asset_verified

        self._lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()
        self._pending_lock = threading.Lock()
        self._pending: PendingUpdate | None = None
        self._state = UpdateState.IDLE
        self._release: ReleaseInfo | None = None
        self._resolved_sha256: str | None = None
        self._checked_at_mono: float = 0.0
        self._checked_at_iso: str | None = None
        self._downloaded_bytes: int = 0
        self._total_bytes: int = 0
        self._error: str | None = None
        self._cancel_event: threading.Event | None = None
        self._install_task: asyncio.Task[None] | None = None

    def status(self) -> UpdateStatus:
        rel = self._release
        update_available = bool(rel and is_newer_version(rel.version, self._current_version))
        asset = rel.asset if (rel and update_available) else None
        has_checksum = bool(
            asset is not None
            and (
                self._resolved_sha256 is not None
                or asset.sha256 is not None
                or (rel is not None and rel.checksums_asset is not None)
            )
        )
        can_auto = bool(
            self._install_info.can_auto_update
            and (not update_available or (asset is not None and has_checksum))
        )
        reason = self._install_info.reason
        if update_available and self._install_info.can_auto_update:
            if asset is None:
                reason = "No matching installer found for this platform — download from GitHub."
            elif not has_checksum:
                reason = "Release lacks SHA-256 verification metadata — download from GitHub."
        return UpdateStatus(
            state=self._state,
            current_version=self._current_version,
            install_kind=self._install_info.kind,
            can_auto_update=can_auto,
            can_auto_update_reason=reason,
            update_available=update_available,
            latest_version=rel.version if rel else None,
            release_url=rel.html_url if rel else GITHUB_RELEASES_PAGE_URL,
            release_notes=rel.notes if (rel and update_available) else "",
            asset_name=asset.name if asset else None,
            asset_size=asset.size if asset else None,
            has_checksum=has_checksum,
            downloaded_bytes=self._downloaded_bytes,
            total_bytes=self._total_bytes,
            error=self._error,
            checked_at_iso=self._checked_at_iso,
        )

    async def startup_sweep(self) -> None:
        """Remove leftover downloaded installers from previous sessions."""
        updates_dir = self._settings.updates_dir

        def _sweep() -> None:
            if updates_dir.is_symlink() or not updates_dir.is_dir():
                return
            for entry in updates_dir.iterdir():
                if entry.is_symlink() or entry.is_file():
                    with contextlib.suppress(OSError):
                        entry.unlink()

        await asyncio.to_thread(_sweep)

    def _apply_check_outcome(
        self, payload: dict[str, Any] | None, fetch_exc: Exception | None
    ) -> None:
        if fetch_exc is None and payload is not None:
            rel = _parse_release_payload(payload, self._install_info.kind)
            self._release = rel
            self._resolved_sha256 = None
            self._checked_at_mono = time.monotonic()
            self._checked_at_iso = datetime.now(UTC).isoformat()
            if rel is not None and is_newer_version(rel.version, self._current_version):
                self._state = UpdateState.AVAILABLE
            else:
                self._state = UpdateState.UP_TO_DATE
            return
        if isinstance(fetch_exc, urllib.error.HTTPError):
            code = fetch_exc.code
            with contextlib.suppress(Exception):
                fetch_exc.close()
            if code in (403, 429):
                self._state = UpdateState.ERROR
                self._error = "GitHub API rate limit reached — try again later."
            elif code == 404:  # noqa: PLR2004
                self._release = None
                self._resolved_sha256 = None
                self._state = UpdateState.UP_TO_DATE
                self._checked_at_mono = time.monotonic()
                self._checked_at_iso = datetime.now(UTC).isoformat()
                self._error = None
            else:
                self._state = UpdateState.ERROR
                self._error = f"GitHub returned HTTP {code}."
            return
        if isinstance(fetch_exc, (urllib.error.URLError, TimeoutError, OSError)):
            self._state = UpdateState.ERROR
            self._error = "Unable to reach GitHub Releases."
        elif isinstance(fetch_exc, UpdateError):
            self._state = UpdateState.ERROR
            self._error = str(fetch_exc)
        else:
            logger.error("Unexpected error while checking for updates", exc_info=fetch_exc)
            self._state = UpdateState.ERROR
            self._error = "Update check failed."

    async def check(self, *, force: bool = False) -> UpdateStatus:
        """Query GitHub Releases (6h TTL cache unless ``force=True``)."""
        if not force and not self._settings.update_check_enabled:
            return self.status()
        async with self._check_lock:
            async with self._lock:
                if self._state in (
                    UpdateState.DOWNLOADING,
                    UpdateState.VERIFYING,
                    UpdateState.READY_TO_RESTART,
                ):
                    return self.status()
                if (
                    not force
                    and self._checked_at_mono > 0
                    and (time.monotonic() - self._checked_at_mono) < CHECK_TTL_SECONDS
                    and self._state in (UpdateState.UP_TO_DATE, UpdateState.AVAILABLE)
                ):
                    return self.status()
                self._state = UpdateState.CHECKING
                self._error = None

            payload: dict[str, Any] | None = None
            fetch_exc: Exception | None = None
            try:
                payload = await _run_io_daemon(self._fetch_release)
            except Exception as exc:
                fetch_exc = exc

            async with self._lock:
                if self._state in (
                    UpdateState.DOWNLOADING,
                    UpdateState.VERIFYING,
                    UpdateState.READY_TO_RESTART,
                ):
                    if isinstance(fetch_exc, urllib.error.HTTPError):
                        with contextlib.suppress(Exception):
                            fetch_exc.close()
                    return self.status()
                self._apply_check_outcome(payload, fetch_exc)
                return self.status()

    async def start_install(self) -> UpdateStatus:
        """Download, verify SHA-256, and stage the installer for post-quit handoff."""
        async with self._lock:
            if self._state in (UpdateState.DOWNLOADING, UpdateState.VERIFYING):
                raise UpdateConflictError("An update download is already in progress.")
            if self._state is UpdateState.READY_TO_RESTART:
                return self.status()
            rel = self._release
            if rel is None or not is_newer_version(rel.version, self._current_version):
                raise UpdateError("No newer release available to install.")
            if not self._install_info.can_auto_update:
                raise UpdateError(self._install_info.reason)
            if rel.asset is None:
                raise UpdateError("No matching installer asset found for this platform.")
            if rel.asset.size > MAX_ASSET_BYTES:
                raise UpdateIntegrityError("Release asset exceeds maximum allowed size.")
            if rel.asset.sha256 is None and rel.checksums_asset is None:
                raise UpdateIntegrityError(
                    "Release has no verifiable SHA-256 checksum; download manually from GitHub."
                )

            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            self._state = UpdateState.DOWNLOADING
            self._error = None
            self._downloaded_bytes = 0
            self._total_bytes = rel.asset.size
            self._install_task = asyncio.create_task(self._run_install(rel, cancel_event))
            return self.status()

    async def _resolve_expected_sha256(self, rel: ReleaseInfo) -> str:
        asset = rel.asset
        if asset is None:
            raise UpdateError("No matching installer asset found for this platform.")
        api_digest = asset.sha256
        file_digest: str | None = None
        if rel.checksums_asset is not None:
            raw = await _run_io_daemon(
                self._fetch_bytes,
                rel.checksums_asset.download_url,
                "text/plain",
                MAX_CHECKSUMS_BYTES,
                HTTP_TIMEOUT_SECONDS,
            )
            checksums = parse_sha256sums(raw.decode("utf-8", errors="replace"))
            file_digest = checksums.get(asset.name)
            if file_digest is None and api_digest is None:
                raise UpdateIntegrityError(
                    f"SHA-256 entry for {asset.name} not found in {_CHECKSUMS_ASSET_NAME}."
                )
        if api_digest and file_digest and not hmac.compare_digest(api_digest, file_digest):
            raise UpdateIntegrityError("SHA-256 mismatch between GitHub API and SHA256SUMS.txt.")
        resolved = file_digest or api_digest
        if resolved is None:
            raise UpdateIntegrityError("Release has no verifiable SHA-256 checksum.")
        return resolved

    def _reset_after_cancel(self) -> None:
        self._error = None
        self._downloaded_bytes = 0
        self._total_bytes = 0
        has_newer = bool(
            self._release and is_newer_version(self._release.version, self._current_version)
        )
        self._state = UpdateState.AVAILABLE if has_newer else UpdateState.IDLE

    def _record_install_failure(
        self, current_task: asyncio.Task[Any] | None, exc: BaseException
    ) -> None:
        if isinstance(exc, urllib.error.HTTPError):
            code = exc.code
            with contextlib.suppress(Exception):
                exc.close()
            logger.warning("Update download failed with HTTP %s", code)
            msg = "Failed to download update installer."
        elif isinstance(exc, UpdateIntegrityError):
            logger.warning("Update integrity verification failed: %s", exc)
            msg = str(exc)
        elif isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
            logger.warning("Update download failed: %s", exc)
            msg = "Failed to download update installer."
        else:
            logger.error("Unexpected error during update download", exc_info=exc)
            msg = "Update download failed."
        if self._install_task is current_task:
            self._error = msg
            self._state = UpdateState.ERROR

    async def _run_install(self, rel: ReleaseInfo, cancel_event: threading.Event) -> None:
        current_task = asyncio.current_task()
        asset = rel.asset
        if asset is None:
            async with self._lock:
                if self._install_task is current_task:
                    self._error = "No matching installer asset found for this platform."
                    self._state = UpdateState.ERROR
            return
        try:
            expected_sha256 = await self._resolve_expected_sha256(rel)
            if cancel_event.is_set():
                raise UpdateCancelledError("Update download cancelled")
            self._resolved_sha256 = expected_sha256

            dest = self._settings.updates_dir / asset.name

            def _on_progress(received: int, total: int) -> None:
                if cancel_event.is_set() or self._install_task is not current_task:
                    return
                self._downloaded_bytes = received
                if total > 0:
                    self._total_bytes = total

            downloaded = await _run_io_daemon(
                self._download_file,
                asset.download_url,
                dest,
                expected_sha256,
                cancel_event,
                _on_progress,
            )
            async with self._lock:
                if cancel_event.is_set() or self._install_task is not current_task:
                    with contextlib.suppress(OSError):
                        downloaded.unlink(missing_ok=True)
                    raise UpdateCancelledError("Update download cancelled")
                self._state = UpdateState.VERIFYING
                pending = PendingUpdate(
                    kind=self._install_info.kind,
                    version=rel.version,
                    installer_path=downloaded,
                    install_dir=self._install_info.install_dir,
                    executable=self._install_info.executable,
                    sha256=expected_sha256,
                    pid_file=self._settings.pid_file,
                )
                with self._pending_lock:
                    self._pending = pending
                self._state = UpdateState.READY_TO_RESTART
        except (UpdateCancelledError, asyncio.CancelledError):
            if self._install_task is current_task:
                self._reset_after_cancel()
        except Exception as exc:
            self._record_install_failure(current_task, exc)
        finally:
            if self._cancel_event is cancel_event:
                self._cancel_event = None
            if self._install_task is current_task:
                self._install_task = None

    async def cancel_install(self) -> UpdateStatus:
        """Cancel an in-flight download or unstage a pending restart (bounded wait)."""
        task = self._install_task
        cancel_ev = self._cancel_event
        if cancel_ev is not None:
            cancel_ev.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=_CANCEL_WAIT_SECONDS)
        async with self._lock:
            if self._cancel_event is cancel_ev:
                self._cancel_event = None
            if self._install_task is task:
                self._install_task = None
            self.discard_pending()
            if self._state in (
                UpdateState.DOWNLOADING,
                UpdateState.VERIFYING,
                UpdateState.READY_TO_RESTART,
                UpdateState.ERROR,
            ):
                self._error = None
                self._downloaded_bytes = 0
                self._total_bytes = 0
                has_newer = bool(
                    self._release and is_newer_version(self._release.version, self._current_version)
                )
                self._state = UpdateState.AVAILABLE if has_newer else UpdateState.IDLE
            return self.status()

    async def open_release_page(self) -> tuple[bool, str]:
        """Open the validated GitHub Release URL in the host default browser."""
        url = validate_release_url(self._release.html_url if self._release else None)
        opened = await _run_io_daemon(_open_release_in_browser, url)
        return bool(opened), url

    def take_pending_update(self) -> PendingUpdate | None:
        with self._pending_lock:
            pending = self._pending
            self._pending = None
            return pending

    def discard_pending(self) -> None:
        """Drop any staged installer and unlink it from disk (used on cancel/unmount failure)."""
        pending = self.take_pending_update()
        if pending is not None:
            with contextlib.suppress(OSError):
                pending.installer_path.unlink(missing_ok=True)

    def run_staged_handoff(self, *, current_pid: int | None = None) -> bool:
        """Re-verify SHA-256 and spawn the staged installer after graceful shutdown."""
        pending = self.take_pending_update()
        if pending is None:
            return False
        if pending.installer_path.is_symlink() or not pending.installer_path.is_file():
            logger.warning(
                "Staged installer missing or symlink at %s; skipping update",
                pending.installer_path,
            )
            return False
        if not pending.sha256 or not _verify_file_sha256(pending.installer_path, pending.sha256):
            logger.error(
                "Staged installer failed pre-handoff SHA-256 verification at %s; aborting",
                pending.installer_path,
            )
            with contextlib.suppress(OSError):
                pending.installer_path.unlink(missing_ok=True)
            return False
        pid = os.getpid() if current_pid is None else current_pid
        try:
            argv = build_handoff_command(pending, current_pid=pid)
            _spawn_update_process(argv)
            logger.info("Launched staged updater for v%s (%s)", pending.version, pending.kind.value)
            return True
        except Exception:
            logger.exception("Failed to launch staged updater for v%s", pending.version)
            return False

    async def shutdown(self) -> None:
        """Abort any active update download on app shutdown (keeps a ready staged update)."""
        task = self._install_task
        if self._cancel_event is not None:
            self._cancel_event.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=_CANCEL_WAIT_SECONDS)
