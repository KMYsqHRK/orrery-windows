"""OpenCode (opencode) CLI adapter."""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path

from host.adapters.base import (
    AgentAdapter,
    DIALOG_ROWS,
    Launch,
    LaunchContext,
    MCP_NAME,
    bottom,
    dialog,
)

OPENCODE_ID = re.compile(r"ses_[A-Za-z0-9_-]{8,64}\Z")

# OpenCode's TUI draws a bottom rule (╹▀▀▀…) and a key-hint footer both on its
# centered welcome screen and at the bottom of a conversation. While working,
# the bottom status bar shows "esc interrupt" (or "esc again to interrupt").
# Its permission prompt has both a heading line ("Permission required") and an
# option line ("Allow once" / "Allow always") near the bottom; requiring both
# at line start keeps transcript mentions of those words from triggering dialog.
OPENCODE_DIALOG_TITLE = re.compile(r"^\s*[┃│]?\s*Permission required\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_DIALOG_ACTION = re.compile(r"^\s*[┃│]?\s*(?:Allow once|Allow always)\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_BUSY = re.compile(r"esc (?:again to )?interrupt", re.IGNORECASE)
OPENCODE_RULE = re.compile(r"^\s*╹▀{8,}")
OPENCODE_FOOTER = re.compile(r"ctrl\+p\s+commands|shift\+tab\s+agents", re.IGNORECASE)


def valid_opencode(conversation: object) -> bool:
    return isinstance(conversation, str) and bool(OPENCODE_ID.match(conversation))


def new_opencode_id() -> str:
    return "ses_" + uuid.uuid4().hex[:24]


def _parse_jsonc(text: str) -> dict | None:
    """Best-effort JSON/JSONC parser for reading user OpenCode config files."""
    cleaned = re.sub(
        r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/',
        lambda m: m.group(0) if m.group(0).startswith('"') else "",
        text,
    )
    cleaned = re.sub(
        r'"(?:\\.|[^"\\])*"|,(\s*[}\]])',
        lambda m: m.group(0) if m.group(0).startswith('"') else m.group(1),
        cleaned,
    )
    try:
        data = json.loads(cleaned)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


_MODELS_CACHE: tuple[tuple, list[str]] | None = None


def opencode_models() -> list[str]:
    """Configured provider/model entries found in OpenCode's user config files.

    Read directly from disk (no CLI spawn) and cached by file mtimes and
    relevant env vars, so local providers such as Ollama or LM Studio show up
    as suggestions in the NEW AGENT dialog immediately without re-parsing on
    every poll.
    """
    global _MODELS_CACHE
    candidates: list[Path] = []
    explicit = os.environ.get("OPENCODE_CONFIG")
    if explicit:
        candidates.append(Path(explicit).expanduser())
    xdg = os.environ.get("XDG_CONFIG_HOME")
    config_dirs = ([Path(xdg).expanduser() / "opencode"] if xdg else []) + [
        Path.home() / ".config" / "opencode",
    ]
    for directory in config_dirs:
        candidates.append(directory / "opencode.jsonc")
        candidates.append(directory / "opencode.json")

    inline = os.environ.get("OPENCODE_CONFIG_CONTENT") or ""
    stamps = []
    for path in candidates:
        try:
            st = path.stat()
            stamps.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((str(path), None, None))
    key = (tuple(stamps), inline)
    if _MODELS_CACHE is not None and _MODELS_CACHE[0] == key:
        return list(_MODELS_CACHE[1])

    found: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = value.strip()
        if value and value not in seen:
            seen.add(value)
            found.append(value)

    def collect(data: dict | None) -> None:
        if not isinstance(data, dict):
            return
        default_model = data.get("model")
        if isinstance(default_model, str):
            add(default_model)
        elif isinstance(default_model, dict):
            pid, mid = default_model.get("providerID"), default_model.get("model")
            if isinstance(pid, str) and isinstance(mid, str) and pid and mid:
                add(f"{pid}/{mid}")
        for section in ("providers", "provider"):
            providers = data.get(section)
            if not isinstance(providers, dict):
                continue
            for pid, pcfg in providers.items():
                models = pcfg.get("models") if isinstance(pcfg, dict) else None
                if isinstance(models, dict):
                    for mid in models:
                        if isinstance(mid, str) and mid:
                            add(f"{pid}/{mid}")

    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        collect(_parse_jsonc(text))
    if inline:
        collect(_parse_jsonc(inline))
    _MODELS_CACHE = (key, found)
    return list(found)


def _opencode_config_content(existing: str | None, server_args: list[str], model: str | None) -> str:
    """Build OPENCODE_CONFIG_CONTENT, preserving any user-supplied inline config."""
    config: dict = {}
    if existing:
        parsed = _parse_jsonc(existing)
        if isinstance(parsed, dict):
            config = parsed
    mcp = config.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
        config["mcp"] = mcp
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        servers = {}
        mcp["servers"] = servers
    servers[MCP_NAME] = {
        "type": "local",
        "command": [sys.executable, *server_args],
    }
    rule = {"action": f"{MCP_NAME}_*", "resource": "*", "effect": "allow"}
    permissions = config.get("permissions")
    if isinstance(permissions, list):
        if rule not in permissions:
            permissions.append(rule)
    else:
        config["permissions"] = [rule]
    if model:
        config["model"] = model
    return json.dumps(config, ensure_ascii=False)


def opencode_dialog(rows: list[str]) -> bool:
    """OpenCode permission prompt near the bottom: both heading and action lines."""
    tail = "\n".join(bottom(rows, 12))
    return bool(OPENCODE_DIALOG_TITLE.search(tail) and OPENCODE_DIALOG_ACTION.search(tail))


def opencode_prompt(rows: list[str]) -> bool:
    """OpenCode's prompt border or key-hint bar (centered on welcome, bottom in chat)."""
    return any(OPENCODE_RULE.match(row) or OPENCODE_FOOTER.search(row) for row in rows)


class OpenCodeAdapter(AgentAdapter):
    id = "opencode"
    label = "OpenCode"
    engine_label = "OPENCODE"
    short_label = "OC"
    chip_color = "#b58be0"
    chip_border = "rgb(181 139 224 / .45)"
    provider_badge = {
        "asset": None,
        "label": "OpenCode",
        "engine": "OpenCode",
        "compact": "OC",
    }
    exe_env = "ORRERY_OPENCODE"
    supports_model = True
    model_placeholder = "Search models or type a name (e.g. ollama/qwen3:32b)"
    model_hint = "In the form provider/model. Ctrl+X M in the terminal changes it later."
    supports_history = False
    image_paste_key = None
    intercept_ctrl_v = False
    cli_exe_names = frozenset({"opencode.exe"})
    client_keywords = ("opencode",)

    def build_launch(self, exe: str, ctx: LaunchContext) -> Launch:
        # --standalone gives each agent a private server so per-agent MCP
        # identity (ORRERY_AGENT / --agent) and model overrides never collide.
        conversation = ctx.conversation
        if not (ctx.resume and valid_opencode(conversation)):
            conversation = new_opencode_id()
        argv = [exe, "--standalone", "--session", conversation]
        ctx.env["OPENCODE_CONFIG_CONTENT"] = _opencode_config_content(
            ctx.env.get("OPENCODE_CONFIG_CONTENT"), ctx.server_args, ctx.model or None)
        return Launch(argv=argv + list(ctx.extra_args or []), env=ctx.env, conversation=conversation)

    def available_models(self) -> list[dict]:
        return [dict(id=name, label=name, efforts=[]) for name in opencode_models()]

    def valid_conversation(self, conversation: object) -> bool:
        return valid_opencode(conversation)

    def normalize_conversation(self, conversation: str) -> str:
        return conversation

    def screen_state(self, rows: list[str]) -> str:
        if opencode_dialog(rows):
            return "dialog"
        if OPENCODE_BUSY.search("\n".join(bottom(rows, 8))):
            return "busy"
        if opencode_prompt(rows):
            return "idle"
        return "dialog" if dialog("\n".join(bottom(rows, DIALOG_ROWS))) else "busy"

    def interrupt_sequences(self, seen_state: str) -> list[tuple[str, float]]:
        if seen_state == "busy":
            return [("\x1b", 0.0), ("\x1b", 0.15)]
        return [("\x1b", 0.0)]


OPENCODE = OpenCodeAdapter()
