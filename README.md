<div align="center">

<img src="assets/corbula-hero.png" alt="Corbula — a local, GNOME-style file browser for your own Telegram channels" width="880" />

<br />
<br />

[![CI](https://img.shields.io/github/actions/workflow/status/yourname/corbula/ci.yml?style=flat-square&label=CI&labelColor=15171d&color=41d3da)](https://github.com/yourname/corbula/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11+-41d3da?style=flat-square&logo=python&logoColor=white&labelColor=15171d)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Linux_·_macOS_·_Windows-c9ced6?style=flat-square&labelColor=15171d)](#-quick-start)
[![License](https://img.shields.io/badge/license-MIT-41d3da?style=flat-square&labelColor=15171d)](LICENSE)
[![Telegram](https://img.shields.io/badge/protocol-MTProto-c9ced6?style=flat-square&logo=telegram&logoColor=white&labelColor=15171d)](https://core.telegram.org/mtproto)

<br />

**The broadcast channels you own, as a familiar desktop file manager.**
Read-only on Telegram · virtual folders that live only on your machine · 100% local, append-only.

<sub>[Quick start](#-quick-start) · [Features](#-features) · [How it works](#-how-it-works) · [Stack](#-stack) · [Windows drive](#-mount-as-a-windows-drive) · [Safety](#-safety)</sub>

</div>

---

Corbula surfaces only **your own channels** and the media inside them, then lets you group that media into **virtual folders** stored locally. Your Telegram messages are never moved, edited, or deleted. The single write the app can make is **uploading** a local file into a folder's bound channel — append-only; nothing existing is ever touched.

> [!NOTE]
> **Example.** You saved `movie.avi` in a private channel you created. Corbula shows it and lets you drag it into a virtual `Videos/` folder. Next launch, the file is in `Videos/` — but on Telegram it still sits untouched in the original channel.

<br />

<div align="center">
<img src="assets/shot-graph.png" alt="Corbula browsing a Telegram account in a native GNOME-style desktop window" width="900" />
</div>

<br />

## ⛓ Why Corbula

<table>
<tr>
<td width="33%" valign="top">

### Only what's yours
The sidebar lists only the broadcast channels **you created**, plus Saved Messages. Groups, DMs and bots are filtered out server-side — nothing else is ever exposed.

</td>
<td width="33%" valign="top">

### Read-only by design
A static guard test fails the build if any write-capable Telegram call sneaks into the source. The one allowed write is `send_file`. Edit, delete, forward and pin stay banned, forever.

</td>
<td width="33%" valign="top">

### Lives on your machine
No cloud, no telemetry, no server beyond `127.0.0.1`. Your folders, ordering, theme and hashed passcode sit in a single local SQLite file. Bytes are streamed on demand, never mirrored to disk.

</td>
</tr>
</table>

---

## ✦ Features

- **Only your own channels.** Private and public broadcast channels where you are the creator, plus Saved Messages. **Hide** channels you don't care about and reveal them with the show-hidden toggle, or **reorder** by drag and drop.
- **Media-first listings.** Photos, videos, documents and audio only — text-only posts are skipped. Switch between grid and list views and scale icons with the zoom control.
- **Virtual folders.** Create arbitrarily **nested** bookmark folders and drag files into them as links, never copies. Drag folders in and out of one another to reorganise.
- **Upload to a bound channel.** Bind a folder to one of your channels; uploaded files are sent there (append-only) and auto-linked into the folder. Subfolders inherit the parent's channel. **This is the only write the app makes to Telegram.**
- **In-app viewer, no disk file.** Open images, PDFs and video/audio straight in the window — bytes are streamed, nothing hits disk. Range-based seeking; **mkv/avi** are remuxed/transcoded on the fly via `ffmpeg`, or play in **VLC** from the local stream.
- **Transfers you control.** Live progress toasts you can **cancel** mid-flight, each with a dismiss button. Separate **Download** and **Download & show in folder** actions.
- **App passcode lock.** Optional salted-hash passcode with auto-lock after inactivity — independent of the Telegram login.
- **Native desktop shell.** Classic File / Settings / About menubar, breadcrumbs, back/forward, and a dark/light theme that **persists across restarts**.
- **Optional Windows drive mount.** Expose your bookmark folders as an append-only Windows drive (WinFsp) — browse them natively from File Explorer and any open dialog. → [details](#-mount-as-a-windows-drive)

<br />

<div align="center">

**A living map of your channels.** The home view lays your channels and bookmark folders out as a force-directed **constellation** — sphere size tracks content volume, links trace nesting and upload bindings. Drag spheres to rearrange, click to open.

<img src="assets/shot-constellation.png" alt="Force-directed constellation graph of a Telegram account's channels and bookmark folders" width="900" />

</div>

<br />

<div align="center">
<img src="assets/shot-media.png" alt="Media-first grid view with photos, video and documents" width="900" />
<br />
<sub>Media-first grid — text posts skipped, icons zoomable, grid or list.</sub>
</div>

---

## ✦ How it works

Corbula speaks **MTProto** directly with your **user account** through Telethon — there is no bot and no intermediary server. Channel listings, message metadata and media bytes are read on demand; nothing is mirrored or cached to disk unless you explicitly download it. Your organisation — virtual folders, hidden channels, ordering, theme, the hashed passcode — lives in a single local SQLite database. The in-app viewer and the optional drive mount both read from the **same single Telethon stream**, so they are as fast as your Telegram link allows.

---

## ✦ Stack

| Layer | Technology |
|-------|------------|
| Telegram client | [Telethon](https://docs.telethon.dev) — MTProto, user session |
| Backend | FastAPI + Uvicorn, bound to `127.0.0.1` |
| Database | SQLite via SQLAlchemy 2.0 async + Alembic |
| Desktop shell | [pywebview](https://pywebview.flowrl.com) |
| Frontend | GNOME Adwaita-style static HTML / CSS / JS |
| Media | `ffmpeg` *(optional — mkv/avi in-app playback)* |
| Drive mount | [WinFsp](https://winfsp.dev) + `winfspy` *(optional, Windows)* |
| Crypto | `cryptg` — native AES-IGE, ~15× faster downloads than the pure-Python fallback |
| Secrets | OS keyring |

---

## ✦ Quick start

> **Prerequisites** — Python 3.11+ and [`uv`](https://docs.astral.sh/uv/). Runs on Linux, macOS and Windows; open/reveal use each platform's native handler.

**1 · Install**

```bash
git clone https://github.com/yourname/corbula.git
cd corbula
uv sync --extra dev
uv run pre-commit install
```

**2 · Run**

```bash
uv run corbula
```

> `corbula` is the installed entry point. After `uv tool install .` (or with `.venv` activated) it runs as a bare `corbula` command; `uv run python -m corbula` also works.

**3 · First launch** — a native window opens:

1. Paste your `api_id` + `api_hash` from [my.telegram.org/apps](https://my.telegram.org/apps).
2. Enter your phone number in E.164 format (`+…`).
3. Enter the login code Telegram sends you.
4. If you have 2FA, enter the cloud password.

The session is cached at `~/.corbula/session.dat`; later launches go straight to the browser. Set an app passcode under **Settings → Security…** to show a lock screen first.

<details>
<summary><b>Optional extras</b></summary>

<br />

- **`ffmpeg`** on PATH — only needed to play `.mkv` / `.avi` in the in-app viewer.
- **`cryptg`** — installed automatically by `uv sync`; provides native AES-IGE and is what makes downloads/streaming fast. Without it, Telethon decrypts in pure Python and video buffers constantly.
- **Drive mount (Windows)** — install the [WinFsp](https://winfsp.dev) driver and run `uv sync --extra mount`. Requires **Python 3.11** (`winfspy` has no wheel for 3.12+; the project pins 3.11 via `.python-version`).

Your `api_id` / `api_hash` are stored in the OS keyring — never in env or on disk in plain text.

</details>

---

## ✦ Mount as a Windows drive

Beyond the GUI, your bookmark folders can be mounted as an **append-only Windows drive** so File Explorer — and any app's open dialog — browses them natively. Install the [WinFsp](https://winfsp.dev) driver and the extra (`uv sync --extra mount`), then use **Settings → Mount as Drive / Unmount Drive**. Windows only; needs **Python 3.11**.

<details>
<summary><b>What works on the drive</b> — all funnelling through the same append-only rules as the GUI</summary>

<br />

- **Browse / open / copy out** — navigate folders, open or copy files anywhere.
- **Copy a file in** → uploaded to that folder's **bound channel** (the only Telegram write) and linked in. A folder with no bound channel refuses the copy and Corbula tells you to set one (right-click → **Set upload channel**).
- **Delete** a file → removes the bookmark link only; the Telegram message is never touched. Deletes are **permanent** (no Recycle Bin on this drive).
- **New folder / rename / move folder** → edits the local bookmark tree.
- **Not allowed:** editing a file's contents in place, overwriting, or renaming a file — Telegram has no such concept, so these are rejected.

Edits on the drive show up in the GUI within a few seconds, and vice-versa.

</details>

<details>
<summary><b>Read speed — mount vs GUI</b></summary>

<br />

Both surfaces pull from the **same single Telethon stream**, so raw throughput is identical — it's bound by your **Telegram link speed** (tens of Mbit/s with `cryptg`), not your disk. The mount layer adds almost nothing (a local no-network benchmark streams ~600 MiB/s). What differs is **video**:

- **Linear reads of any file** — copying out, opening a document or photo, any straight start-to-end read — run at full link speed on both, identically.
- **The GUI is better for video playback.** It strips the mkv pre-media header block, transcodes mkv/avi on the fly, and serves HTTP Range so players seek cheaply. The mount hands raw bytes, so a seeking player reopens the download on each jump and mkv stalls. For smooth `.mkv` / `.avi`, use the in-app viewer or **Open in VLC**.

</details>

---

## ✦ Safety

- **Append-only on Telegram.** Reads use `iter_dialogs`, `iter_messages`, `get_messages`, `download_media` and `iter_download`. The single write is `send_file` (folder upload), confined to `telegram/uploader.py`; edit / delete / forward / pin are never wired. The drive mount obeys the same rule.
- **Only your channels.** Dialogs are filtered to broadcast channels where the current user is the creator (`Channel.creator == True`); nothing else is exposed to the UI.
- **Local state.** Virtual folders, hidden channels, ordering, theme, login persistence and the hashed passcode live in `~/.corbula/corbula.sqlite3`. The passcode is stored only as a salted PBKDF2 verifier, never in plain text.
- **No disk writes for viewing.** The in-app viewer streams images, PDFs and A/V through `127.0.0.1` into the window; mkv/avi are remuxed on the fly via `ffmpeg` (still no disk). Only an explicit **Download** persists a file.
- **Credentials.** Stay in the OS keyring; the Telethon session file is the only sensitive artifact on disk — back it up or delete it to revoke. The app passcode is a local UI gate, **not encryption**: anyone with filesystem access to the SQLite DB can read your virtual folders.

---

<details>
<summary><b>✦ Development</b></summary>

<br />

```bash
uv run ruff check .
uv run black --check .
uv run mypy src
uv run pytest
```

Coverage target: **≥ 80%**. A guard test ([`tests/test_no_mutation.py`](tests/test_no_mutation.py)) fails the build if any write-capable Telegram call appears in `src/`, except the allowlisted `send_file` in `telegram/uploader.py`.

</details>

<details>
<summary><b>✦ Project layout</b></summary>

<br />

```
src/corbula/
  __main__.py       # pywebview launcher
  app.py            # FastAPI factory
  config.py         # Settings + keyring-backed credentials
  telegram/         # Telethon wrapper (client, auth, readers, uploader)
  db/               # SQLAlchemy models, Alembic, repositories
  services/         # browse / folder / upload / download / settings /
                    #   security / transcode / mount helpers
  api/v1/           # HTTP routers (chats, folders, downloads, thumbs,
                    #   media, settings, security, auth, mount)
  mount/            # optional WinFsp drive (Windows-only): bridge, tree,
                    #   reader, writer, notices, operations, manager, service
  ui/               # GNOME Adwaita-style HTML/CSS/JS
tests/              # unit + integration + guard
```

</details>

<details>
<summary><b>✦ Disclaimer</b></summary>

<br />

Unofficial third-party client. **Not affiliated with, authorised, or endorsed by Telegram.** You run it with your **own** Telegram API credentials (`api_id` / `api_hash` from [my.telegram.org/apps](https://my.telegram.org/apps)) and are bound by Telegram's [API Terms of Service](https://core.telegram.org/api/terms). The app drives a **user account** over MTProto; automating a user account can, if abused, lead to rate-limiting (`FloodWaitError`) or account restrictions — use it responsibly and do not share your credentials. Provided "as is", without warranty of any kind.

**WinFsp** (optional, for the drive mount) is a separate GPLv3-licensed driver you install yourself from [winfsp.dev](https://winfsp.dev); it is not bundled or redistributed here.

</details>

---

<div align="center">
<sub><b>Corbula</b> — <i>corbula</i>, Latin for "little basket." · MIT License — see <a href="LICENSE">LICENSE</a></sub>
</div>
