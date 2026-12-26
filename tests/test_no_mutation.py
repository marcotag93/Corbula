"""Static AST guard: enforce scoped use of Telethon across the codebase.

If this test fails, somebody added a write-capable Telegram call or imported
Telethon outside the dedicated wrapper modules. Sanctioned Telegram mutations
are restricted to ``src/corbula/telegram/uploader.py``: ``send_file`` plus the
exact ``channels`` imports ``CreateChannelRequest`` and
``DeleteMessagesRequest as ChannelDeleteMessagesRequest`` for sync Auto-GC.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "corbula"

FORBIDDEN_REQUEST_NAMES = frozenset(
    {
        "CreateChannelRequest",
        "DeleteChannelRequest",
        "DeleteHistoryRequest",
        "DeleteMessagesRequest",
        "DeleteParticipantHistoryRequest",
        "EditAdminRequest",
        "EditBannedRequest",
        "EditChatTitleRequest",
        "EditMessageRequest",
        "EditPhotoRequest",
        "EditTitleRequest",
        "ForwardMessagesRequest",
        "KickParticipantRequest",
        "LeaveChannelRequest",
        "PinMessageRequest",
        "SendMediaRequest",
        "SendMessageRequest",
        "SendMultiMediaRequest",
        "UpdatePinnedMessageRequest",
        "UpdateProfileRequest",
        "UpdateUsernameRequest",
    }
)

FORBIDDEN_METHOD_NAMES = frozenset(
    {
        "delete_dialog",
        "delete_messages",
        "edit_admin",
        "edit_message",
        "edit_permissions",
        "forward_messages",
        "kick_participant",
        "pin_message",
        "send_file",
        "send_message",
        "unpin_message",
    }
)

FORBIDDEN_SYMBOLS = FORBIDDEN_REQUEST_NAMES | FORBIDDEN_METHOD_NAMES

# Keyed by POSIX path relative to ``src/corbula``.
ALLOWED_MUTATIONS: dict[str, frozenset[str]] = {
    "telegram/uploader.py": frozenset({"send_file"}),
}

# Exact ``from <module> import <name> [as <alias>]`` exceptions keyed by
# relative POSIX path. ``DeleteMessagesRequest`` is never broadly allowlisted
# so ``messages.DeleteMessagesRequest`` and attribute/name access stay blocked.
ALLOWED_IMPORTS: dict[str, frozenset[tuple[str, str, str | None]]] = {
    "telegram/uploader.py": frozenset(
        {
            (
                "telethon.tl.functions.channels",
                "DeleteMessagesRequest",
                "ChannelDeleteMessagesRequest",
            ),
            (
                "telethon.tl.functions.channels",
                "CreateChannelRequest",
                None,
            ),
        }
    ),
}

RESTRICTED_ALIASES = frozenset(
    alias for entries in ALLOWED_IMPORTS.values() for _, _, alias in entries if alias is not None
)

ALL_FORBIDDEN_SYMBOLS = FORBIDDEN_SYMBOLS | RESTRICTED_ALIASES

ALLOWED_TELETHON_IMPORTERS = frozenset(
    {
        "telegram/auth.py",
        "telegram/client.py",
        "telegram/readers.py",
        "telegram/uploader.py",
    }
)


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_str(node.left)
        right = _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_telethon_module(name: str | None) -> bool:
    return bool(name) and (name == "telethon" or name.startswith("telethon."))


def _call_target_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _call_arg_str(node: ast.Call, pos: int, kw_name: str) -> str | None:
    arg_node: ast.AST | None = node.args[pos] if len(node.args) > pos else None
    if arg_node is None:
        arg_node = next((kw.value for kw in node.keywords if kw.arg == kw_name), None)
    return _const_str(arg_node) if arg_node is not None else None


def _mutation_offender(
    node: ast.AST,
    allowed: frozenset[str],
    *,
    allowed_imports: frozenset[tuple[str, str, str | None]] = frozenset(),
    allowed_names: frozenset[str] = frozenset(),
) -> list[tuple[int, str]]:
    forbidden = ALL_FORBIDDEN_SYMBOLS - allowed
    offenders: list[tuple[int, str]] = []
    if isinstance(node, ast.Attribute) and node.attr in forbidden:
        offenders.append((node.lineno, f".{node.attr}"))
    elif isinstance(node, ast.Name):
        exempt = allowed_names if isinstance(node.ctx, ast.Load) else frozenset()
        if node.id in forbidden - exempt:
            offenders.append((node.lineno, node.id))
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if node.name in forbidden:
            offenders.append((node.lineno, f"def {node.name}"))
    elif isinstance(node, ast.Import):
        offenders.extend(
            (node.lineno, f"import {alias.name} as {alias.asname}")
            for alias in node.names
            if alias.asname in forbidden
        )
    elif isinstance(node, ast.ImportFrom):
        for alias in node.names:
            if alias.name in forbidden or alias.asname in forbidden:
                if (
                    node.level == 0
                    and node.module is not None
                    and (node.module, alias.name, alias.asname) in allowed_imports
                ):
                    continue
                detail = (
                    f"import {alias.name} as {alias.asname}"
                    if alias.asname is not None
                    else f"import {alias.name}"
                )
                offenders.append((node.lineno, detail))
    elif isinstance(node, ast.Call) and _call_target_name(node.func) == "getattr":
        attr_name = _call_arg_str(node, 1, "name")
        if attr_name in forbidden:
            offenders.append((node.lineno, f"getattr(..., {attr_name!r})"))
    return offenders


def _find_mutation_offenders(source: str, rel_posix: str) -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=rel_posix)
    allowed = ALLOWED_MUTATIONS.get(rel_posix, frozenset())
    allowed_imports = ALLOWED_IMPORTS.get(rel_posix, frozenset())
    allowed_names: set[str] = set()
    if allowed_imports:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
                for alias in node.names:
                    if (node.module, alias.name, alias.asname) in allowed_imports:
                        allowed_names.add(alias.asname or alias.name)
    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        offenders.extend(
            _mutation_offender(
                node,
                allowed,
                allowed_imports=allowed_imports,
                allowed_names=frozenset(allowed_names),
            )
        )
    return offenders


def _telethon_import_offender(node: ast.AST) -> list[tuple[int, str]]:
    if isinstance(node, ast.Import):
        return [
            (node.lineno, f"import {alias.name}")
            for alias in node.names
            if _is_telethon_module(alias.name)
        ]
    if isinstance(node, ast.ImportFrom) and node.level == 0 and _is_telethon_module(node.module):
        return [(node.lineno, f"from {node.module} import ...")]
    if isinstance(node, ast.Call):
        target = _call_target_name(node.func)
        if target in {"import_module", "__import__"}:
            mod_name = _call_arg_str(node, 0, "name")
            if _is_telethon_module(mod_name):
                return [(node.lineno, f"{target}({mod_name!r})")]
            if target == "import_module":
                pkg_name = _call_arg_str(node, 1, "package")
                if _is_telethon_module(pkg_name):
                    return [(node.lineno, f"{target}(..., package={pkg_name!r})")]
    return []


def _find_telethon_import_offenders(source: str, rel_posix: str) -> list[tuple[int, str]]:
    if rel_posix in ALLOWED_TELETHON_IMPORTERS:
        return []
    tree = ast.parse(source, filename=rel_posix)
    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        offenders.extend(_telethon_import_offender(node))
    return offenders


def test_no_write_capable_telethon_usage() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel_posix = path.relative_to(SRC).as_posix()
        source = path.read_text(encoding="utf-8")
        for lineno, detail in _find_mutation_offenders(source, rel_posix):
            offenders.append(f"{rel_posix}:{lineno}: {detail}")
    msg = "Write-capable Telegram call found — append-only invariant broken:\n" + "\n".join(
        offenders
    )
    assert not offenders, msg


def test_only_telegram_wrapper_imports_telethon() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel_posix = path.relative_to(SRC).as_posix()
        source = path.read_text(encoding="utf-8")
        for lineno, detail in _find_telethon_import_offenders(source, rel_posix):
            offenders.append(f"{rel_posix}:{lineno}: {detail}")
    msg = "Telethon import outside telegram/{auth,client,readers,uploader}.py:\n" + "\n".join(
        offenders
    )
    assert not offenders, msg


def test_ast_guard_catches_evasion_patterns() -> None:
    # Multiline attribute calls (parenthesised and backslash-continued).
    assert _find_mutation_offenders("(client.\ndelete_messages(chat, [1]))\n", "services/x.py")
    assert _find_mutation_offenders("client.\\\ndelete_messages(chat, [1])\n", "services/x.py")

    # Dynamic getattr (literal and concatenated).
    assert _find_mutation_offenders('getattr(client, "delete_messages")\n', "services/x.py")
    assert _find_mutation_offenders('getattr(client, "send_" + "file")\n', "services/x.py")

    # __init__.py files are scanned too.
    assert _find_mutation_offenders(
        "from telethon.tl.functions.messages import DeleteHistoryRequest\n",
        "services/__init__.py",
    )
    assert _find_telethon_import_offenders("import telethon\n", "services/__init__.py")

    # Expanded mutation requests are caught.
    for req in ("SendMultiMediaRequest", "DeleteHistoryRequest", "EditChatTitleRequest"):
        assert _find_mutation_offenders(f"x = {req}()\n", "telegram/readers.py")

    # Allowlist matches exact relative path telegram/uploader.py, not bare filename.
    assert not _find_mutation_offenders("client.send_file(chat, f)\n", "telegram/uploader.py")
    assert _find_mutation_offenders("client.send_file(chat, f)\n", "services/uploader.py")
    assert _find_mutation_offenders("client.delete_messages(chat, [1])\n", "telegram/uploader.py")

    # Dynamic Telethon imports are blocked outside wrapper modules.
    assert _find_telethon_import_offenders(
        'import importlib\nimportlib.import_module("telethon.tl")\n',
        "services/x.py",
    )
    assert _find_telethon_import_offenders(
        'import importlib\nimportlib.import_module(".tl", package="telethon")\n',
        "services/x.py",
    )
    assert _find_telethon_import_offenders(
        '__import__("telethon")\n',
        "services/x.py",
    )

    # Docstrings and comments do not trigger false positives.
    doc_only = '"""Never call delete_messages or DeleteMessagesRequest."""\n# client.send_file()\n'
    assert not _find_mutation_offenders(doc_only, "services/x.py")


def test_ast_guard_scoped_sync_channel_imports() -> None:
    channel_delete = (
        "from telethon.tl.functions.channels import (\n"
        "    DeleteMessagesRequest as ChannelDeleteMessagesRequest,\n"
        ")\n"
        "req = ChannelDeleteMessagesRequest(channel=ch, id=[1])\n"
    )
    create_channel = (
        "from telethon.tl.functions.channels import CreateChannelRequest\n"
        "req = CreateChannelRequest(title='Corbula Sync', about='x', broadcast=True)\n"
    )

    # Allowed exclusively inside telegram/uploader.py.
    assert not _find_mutation_offenders(channel_delete, "telegram/uploader.py")
    assert not _find_mutation_offenders(create_channel, "telegram/uploader.py")

    # Blocked everywhere else, including services/sync_service.py and telegram/readers.py.
    for other in ("services/sync_service.py", "telegram/readers.py", "services/uploader.py"):
        assert _find_mutation_offenders(channel_delete, other)
        assert _find_mutation_offenders(create_channel, other)

    # Re-exporting the uploader alias into another module is also blocked.
    assert _find_mutation_offenders(
        "from .uploader import ChannelDeleteMessagesRequest\n",
        "telegram/readers.py",
    )

    # Non-channel delete, unaliased import, wrong alias, relative import,
    # attribute access, bare name, and destructive ops remain blocked even in uploader.py.
    blocked_in_uploader = (
        "from telethon.tl.functions.messages import DeleteMessagesRequest\n",
        (
            "from telethon.tl.functions.messages import "
            "DeleteMessagesRequest as ChannelDeleteMessagesRequest\n"
        ),
        "from telethon.tl.functions.channels import DeleteMessagesRequest\n",
        "from telethon.tl.functions.channels import DeleteMessagesRequest as DelReq\n",
        "from .channels import DeleteMessagesRequest as ChannelDeleteMessagesRequest\n",
        "from telethon.tl.functions.channels import CreateChannelRequest as MakeCh\n",
        "from telethon.tl.functions.messages import CreateChannelRequest\n",
        "req = functions.channels.DeleteMessagesRequest(channel=ch, id=[1])\n",
        "req = functions.channels.CreateChannelRequest(title='x')\n",
        "req = DeleteMessagesRequest(channel=ch, id=[1])\n",
        "req = CreateChannelRequest(title='x')\n",
        "req = ChannelDeleteMessagesRequest(channel=ch, id=[1])\n",
        "client.delete_messages(chat, [1])\n",
        'getattr(client, "delete_messages")\n',
        'getattr(channels, "DeleteMessagesRequest")\n',
        "from telethon.tl.functions.messages import DeleteHistoryRequest\n",
        "from telethon.tl.functions.channels import DeleteChannelRequest\n",
        "from telethon.tl.functions.channels import DeleteParticipantHistoryRequest\n",
        "from telethon.tl.functions.channels import UpdateUsernameRequest\n",
        "client.edit_message(chat, 1, 'x')\n",
        "from telethon.tl.functions.messages import EditMessageRequest\n",
        # Shadowing or rebinding an allowed import name is also blocked even when
        # the sanctioned import is present in the same module.
        channel_delete + "ChannelDeleteMessagesRequest = other\n",
        create_channel + "CreateChannelRequest = other\n",
        channel_delete + "from .other import evil as ChannelDeleteMessagesRequest\n",
        channel_delete + "import other as ChannelDeleteMessagesRequest\n",
        channel_delete + "def ChannelDeleteMessagesRequest():\n    pass\n",
    )
    for snippet in blocked_in_uploader:
        assert _find_mutation_offenders(snippet, "telegram/uploader.py"), snippet
