"""Static guard: enforce read-only use of Telethon across the codebase.

If this test fails, somebody added a write-capable Telegram call. The whole
point of Corbula is that the remote account is never mutated.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "corbula"

FORBIDDEN_SYMBOLS = (
    "DeleteMessagesRequest",
    "EditMessageRequest",
    "ForwardMessagesRequest",
    "PinMessageRequest",
    "UpdatePinnedMessageRequest",
    "SendMediaRequest",
    "SendMessageRequest",
    ".send_message(",
    ".send_file(",
    ".edit_message(",
    ".forward_messages(",
    ".delete_messages(",
    ".pin_message(",
    ".unpin_message(",
    ".edit_admin(",
    ".kick_participant(",
)

ALLOWED_FILES = {
    # Auth ops (sign_in / log_out) live in auth.py; they are session
    # operations, not message mutation, but the patterns above don't match
    # them, so no allowlist required.
    #
    # uploader.py is the single sanctioned append-only write surface: it may
    # call send_file (upload to an owned channel) and nothing else. Every other
    # mutation (edit / delete / forward / pin) stays banned here too.
    "uploader.py": {".send_file("},
}


def test_no_write_capable_telethon_usage() -> None:
    offenders: list[tuple[Path, int, str]] = []
    for path in SRC.rglob("*.py"):
        if path.name == "__init__.py":
            continue
        allowed = ALLOWED_FILES.get(path.name, set())
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _is_comment_or_string(line):
                continue
            for sym in FORBIDDEN_SYMBOLS:
                if sym in allowed:
                    continue
                if sym in line:
                    offenders.append((path.relative_to(SRC.parent.parent), lineno, line.strip()))
    detail = "\n".join(f"{p}:{ln}: {src}" for p, ln, src in offenders)
    msg = "Write-capable Telegram call found — read-only invariant broken:\n" + detail
    assert not offenders, msg


_COMMENT_RE = re.compile(r"^\s*#")


def _is_comment_or_string(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return bool(_COMMENT_RE.match(line))


def test_only_readers_import_telethon_entities() -> None:
    bad: list[Path] = []
    for path in SRC.rglob("*.py"):
        if path.name in {"__init__.py"}:
            continue
        if path.parts[-2:] == ("telegram", "readers.py"):
            continue
        if path.parts[-2:] == ("telegram", "client.py"):
            continue
        if path.parts[-2:] == ("telegram", "auth.py"):
            continue
        if path.parts[-2:] == ("telegram", "uploader.py"):
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(from|import)\s+telethon", text, flags=re.MULTILINE):
            bad.append(path.relative_to(SRC.parent.parent))
    assert not bad, "Telethon import outside telegram/{client,auth,readers}.py:\n" + "\n".join(
        str(p) for p in bad
    )
