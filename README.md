<div align="center">

<img src="assets/corbula-mark-teal.png" alt="Corbula logo" width="88" />

# Corbula

**Your own Telegram channels, as a desktop file manager.**

Organise media from channels you own into local virtual folders, stream without saving to disk, and optionally sync across devices — 100% local, zero third-party servers.

<br />

[![CI](https://github.com/marcotag93/Corbula/actions/workflows/ci.yml/badge.svg)](https://github.com/marcotag93/Corbula/actions/workflows/ci.yml)
[![Build Releases](https://github.com/marcotag93/Corbula/actions/workflows/build-releases.yml/badge.svg)](https://github.com/marcotag93/Corbula/actions/workflows/build-releases.yml)
[![Python](https://img.shields.io/badge/python-3.11+-41d3da?style=flat-square&logo=python&logoColor=white&labelColor=18181a)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Linux_·_macOS_·_Windows-c9ced6?style=flat-square&labelColor=18181a)](#install)
[![License](https://img.shields.io/badge/license-MIT-41d3da?style=flat-square&labelColor=18181a)](LICENSE)

<sub>[Author](#author) · [Features](#features) · [Install](#install) · [Drive mount](#mount-as-a-drive) · [Sync & Privacy](#sync--privacy) · [Development](#development)</sub>

</div>

---

Corbula shows **only the Telegram broadcast channels you own** (plus Saved Messages) and lets you organise their media into local virtual folders, `#tags`, and Smart Views stored on your machine. Your media on Telegram is never moved, edited, or deleted.

<div align="center">
<img src="assets/shot-explorer.png" alt="Corbula desktop file manager showing Details view, expandable folder tree, Smart Views, tags, and right-side Inspector" width="900" />
<br />
<sub>Details view with expandable folder tree, Smart Views, tags, right-side Inspector, and live Sync status.</sub>
</div>

---

## Author

**Marco Tagliaferri, PhD**
🏛️ [Center for Mind/Brain Sciences (CIMeC)](https://www.cimec.unitn.it/), University of Trento, Italy

[![Email](https://img.shields.io/badge/Email-marco.tagliaferri%40unitn.it-D14836?style=flat&logo=gmail&logoColor=white)](mailto:marco.tagliaferri@unitn.it)
[![Email](https://img.shields.io/badge/Email-marco.tagliaferri93%40gmail.com-D14836?style=flat&logo=gmail&logoColor=white)](mailto:marco.tagliaferri93@gmail.com)
[![ORCID](https://img.shields.io/badge/ORCID-0000--0002--1800--3977-A6CE39?style=flat&logo=orcid&logoColor=white)](https://orcid.org/0000-0002-1800-3977)
[![GitHub](https://img.shields.io/badge/GitHub-marcotag93-181717?style=flat&logo=github)](https://github.com/marcotag93)

---

## Features

### Organise without moving files
- **Your channels only** — browse broadcast channels you created and Saved Messages; hide, drag-reorder, or colour-code them.
- **Virtual folders, tags & Smart Views** — nest bookmark folders, drag-and-drop or copy/cut/paste (`Ctrl+C`/`X`/`V`) with full undo/redo (`Ctrl+Z`/`Y`), add local `#tags`, and save filters as Smart Views.
- **Desktop file explorer** — switch between **Details**, **Grid**, and **List** views, sort by column, multi-select (`Shift+Click`, `Ctrl+Click`, `Ctrl+A`), resize or collapse the sidebar (`Ctrl+B`), inspect metadata in the side **Inspector** (`Alt+I`), and preview instantly with **Quick Look** (`Space`).
- **Instant library search & cleanup** — search every bookmarked file locally by name, type, size, or tag (`Ctrl+K`), jump straight to its folder, and spot or clean up bookmarks deleted on Telegram.

### Stream, play & transfer
- **Zero-disk streaming** — view images, PDFs, audio, and video straight in the app (with native OS fullscreen and audio/subtitle track switching); `mkv`/`avi` files remux on the fly via `ffmpeg` without re-encoding video.
- **External video players** — choose **Built-in**, **VLC**, **Frame Player** (Windows / macOS), **mpv**, or **IINA** (macOS) as your default player in Preferences, or switch per video from the viewer or context menu.
- **Transfers & uploads** — bind any folder to a channel you own to upload straight into it; monitor or cancel downloads and uploads from the status-bar **Transfers** queue.

> [!TIP]
> For long or `mkv`/`avi` videos, an external player (**VLC**, **Frame Player**, **mpv**, or **IINA**) offers instant seeking and native codec support. On Windows, open videos from inside Corbula rather than off a mounted drive for the fastest seeking.

### Visual library map
Home lays out your channels and bookmark folders as an interactive **constellation** — sphere size reflects folder volume, and links trace nesting and upload channels.

<div align="center">
<img src="assets/shot-constellation.png" alt="Corbula Home constellation mapping channels and bookmark folders as an interactive force-directed graph" width="900" />
<br />
<sub>Home constellation — drag spheres to rearrange, scroll to zoom, right-drag to pan, click to open.</sub>
</div>

---

## Install

### Download a prebuilt release

Grab the latest build from [GitHub Releases](https://github.com/marcotag93/Corbula/releases/latest) (verified with `SHA256SUMS.txt` — no Python required):

- **Windows** — `Corbula-<ver>-windows-x64-setup.exe` (**Setup Installer**, recommended: shortcuts, faster startup, in-app updates) or `Corbula-<ver>-windows-x64-portable.exe` (**Portable**, single file, no installation).
- **macOS (Apple Silicon)** — `Corbula-<ver>-macos-arm64.dmg` *(unsigned: on first launch, right-click → **Open**)*.
- **Linux (x86_64, Ubuntu 24.04+ / glibc ≥ 2.39)** — `Corbula_<ver>_amd64.deb` (`sudo apt install ./Corbula_*.deb`) or `Corbula-<ver>-x86_64.AppImage`.

Corbula checks GitHub Releases for new versions and notifies you in-app. Setup (Windows), `.app` (macOS), and `.deb` (Linux) installs can download, SHA-256-verify, and install updates automatically; Portable and AppImage builds link straight to the release page.

### First launch

1. Get your personal `api_id` and `api_hash` at [my.telegram.org/apps](https://my.telegram.org/apps) and enter them in Corbula.
2. Sign in with your phone number (`+…`), login code, and 2FA password if enabled.

Your credentials live in the OS keyring and your session is cached locally in `~/.corbula/`. Closing the window keeps Corbula running in the system tray (Windows/Linux) or Dock (macOS).

### Platform prerequisites & optional tools

<details>
<summary><b>Windows</b> — optional tools (no required system packages)</summary>

| Tool | Purpose |
| :--- | :--- |
| `ffmpeg` on `PATH` | `mkv` / `avi` playback in the built-in viewer |
| VLC / [Frame Player](https://frameplayer.app) / `mpv` | External video player |
| [WinFsp](https://winfsp.dev) | Drive mount (`uv sync --extra mount`; Python 3.11 if running from source) |
| [HEVC Video Extensions](https://apps.microsoft.com/detail/9nmzlz57r3t7) | H.265 playback in the built-in viewer |

</details>

<details>
<summary><b>macOS</b> — optional tools (HEVC decodes natively)</summary>

| Tool | Purpose |
| :--- | :--- |
| `ffmpeg` (`brew install ffmpeg`) | `mkv` / `avi` playback in the built-in viewer |
| VLC / [Frame Player](https://frameplayer.app) / `mpv` / [IINA](https://iina.io) | External video player |
| [macFUSE](https://macfuse.github.io) or [FUSE-T](https://www.fuse-t.org) | Drive mount |

</details>

<details>
<summary><b>Linux (Debian / Ubuntu 24.04+ &amp; Fedora)</b> — runtime &amp; optional tools</summary>

The `.deb` package installs desktop dependencies automatically. For the **AppImage** on Debian/Ubuntu:

```bash
sudo apt install \
  libwebkit2gtk-4.1-0 gir1.2-gtk-3.0 gir1.2-webkit2-4.1 \
  gir1.2-ayatanaappindicator3-0.1 \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav gstreamer1.0-gl
```

Building **from source** also requires:
- **Debian/Ubuntu:** `libgirepository1.0-dev libcairo2-dev pkg-config` (plus the packages above)
- **Fedora:** `sudo dnf install gobject-introspection-devel cairo-gobject-devel pkgconf-pkg-config gtk3 webkit2gtk4.1`

Optional: `ffmpeg` (`mkv`/`avi` in-app), `vlc` / `mpv` (external player), `libfuse-dev` / `fuse-devel` (drive mount), and GNOME Keyring or KWallet. On GNOME, an AppIndicator extension is needed for the tray icon.

</details>

### Run from source

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) (plus Linux system packages above if on Linux):

```bash
git clone https://github.com/marcotag93/Corbula.git
cd Corbula
uv sync --extra dev
uv run corbula
```

---

## Mount as a drive

Mount your virtual bookmark folders as a local drive (`T:` on Windows, `~/CorbulaDrive` on Linux/macOS) and open files from any app or file manager.

1. Install your platform's driver (`WinFsp`, `macFUSE`/`FUSE-T`, or `libfuse`) — and `uv sync --extra mount` if running from source.
2. Open **Settings → Mount as Drive…** (you can also enable **Auto-mount on startup and unlock** under **Settings → Security → Playback & Drive**).

On the drive you can browse, copy files out, drop files into a folder to upload to its bound channel, create/rename/move folders, or remove bookmark links (Telegram messages are never deleted; overwrites and file renames are blocked).

---

## Sync & Privacy

- **Cross-machine Folder Sync (optional):** Mirror your folders, bookmarks, tags, Smart Views, and channel preferences across devices using Telegram — no external server. Enable it under **Settings → Security → Folder Sync**. By default Corbula creates a private **`Corbula Sync`** channel (hidden from your sidebar and Home map) and automatically compacts and cleans up old sync files in the background — or you can pick any channel you own, or Saved Messages with manual Safe Prune. Turn on **AES-256-GCM end-to-end encryption** with a separate sync passphrase to encrypt folder names and metadata before upload.
- **Your media stays untouched:** Corbula never edits, forwards, or deletes your media messages. The only Telegram writes are files you explicitly upload and Corbula's own tiny sync files inside a dedicated sync channel.
- **100% local & locked down:** Your library lives in `~/.corbula/corbula.sqlite3`, API credentials stay in the OS keyring, fonts are bundled locally (zero external font requests), and the local API listens only on `127.0.0.1` with per-session CSRF protection.
- **App Lock, Storage Limit & System Health:** Protect the app with an optional local passcode and auto-lock (which also unmounts the drive while locked), set a self-imposed storage cap, and inspect `cryptg`, `ffmpeg`, video players, drive mount, cache, and logs anytime via **Settings → System Health…** (or **About**).

---

## Development

Built with Python 3.11+, [Telethon](https://docs.telethon.dev) + `cryptg`, FastAPI, SQLite (SQLAlchemy 2.0 async), [pywebview](https://pywebview.flowrl.com), and Vanilla JS ES modules. Optional runtime overrides are documented in [`.env.example`](.env.example).

```bash
uv run ruff check .
uv run black --check .
uv run mypy src
uv run python -m corbula --self-check
uv run pytest
node --test "tests/js/*.test.mjs"
```

An AST guard test ([`tests/test_no_mutation.py`](tests/test_no_mutation.py)) fails CI if any write-capable Telegram call appears outside `src/corbula/telegram/uploader.py`. To verify a real drive mount out-of-process against a fake tree, run `uv run python scripts/mount_spike.py`.

<details>
<summary><b>Local Windows packaging</b> (Portable &amp; Setup Installer)</summary>

```powershell
uv sync --extra mount --extra build
uv run python .github/packaging/make_icons.py ico
# Portable (onefile):
$env:CORBULA_WIN_BUNDLE="onefile"; uv run pyinstaller --noconfirm .github/packaging/corbula.spec
# Setup Installer (onedir + Inno Setup 6):
$env:CORBULA_WIN_BUNDLE="onedir"; uv run pyinstaller --clean --noconfirm .github/packaging/corbula.spec
iscc.exe /DMyAppVersion=1.0.0 .github\packaging\windows\corbula.iss
```

Optional host tools (`ffmpeg`, VLC, Frame Player, `mpv`, `WinFsp`) stay external and are not bundled.

</details>

---

## Disclaimer

Corbula is an independent, unofficial third-party client. **Neither Corbula nor its author is affiliated with, associated with, authorised by, or endorsed by Telegram in any way.**

- **Respect Telegram's policies:** You run Corbula with your own API credentials and must always comply with Telegram's [Terms of Service](https://telegram.org/tos) and [API Terms of Service](https://core.telegram.org/api/terms). Abusing a user account can lead to rate-limiting or account restrictions.
- **Telegram is not unlimited storage:** Corbula is meant to organise media you already keep on Telegram, not to treat Telegram as an infinite free drive. Use the built-in **Storage limit** responsibly.
- **No responsibility & no warranty:** Provided "as is", without warranty of any kind. **The author is not responsible for any content uploaded, stored, or accessed on Telegram, nor for how users choose to use Corbula.** You are solely responsible for your account and your usage.

Third-party drivers (`WinFsp`, `macFUSE` / `FUSE-T`, `libfuse`) are installed separately and are not bundled or redistributed here.

---

<div align="center">
<sub><b>Corbula</b> — <i>corbula</i>, Latin for "little basket." · MIT License — see <a href="LICENSE">LICENSE</a></sub>
</div>
