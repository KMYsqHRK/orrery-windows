"""OpenCode (opencode) CLI adapter."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from host.adapters.base import (
    AgentAdapter,
    DIALOG_ROWS,
    Launch,
    LaunchContext,
    MCP_NAME,
    bottom,
    clip_history_text,
    dialog,
    tool_summary,
)

OPENCODE_ID = re.compile(r"ses_[A-Za-z0-9_-]{8,64}\Z")

# OpenCode's TUI draws a bottom rule (╹▀▀▀…) and a key-hint footer both on its
# centered welcome screen and at the bottom of a conversation. While working,
# the bottom status bar shows "esc interrupt" (or "esc again to interrupt").
# Its permission prompt has both a heading line ("Permission required") and an
# option line ("Allow once" / "Allow always") near the bottom; requiring both
# at line start keeps transcript mentions of those words from triggering dialog.
OPENCODE_DIALOG_TITLE = re.compile(r"^\s*[┃│]?\s*(?:△\s*)?Permission required\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_DIALOG_ACTION = re.compile(r"^\s*[┃│]?\s*(?:Allow once|Allow always)\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_BUSY = re.compile(r"esc (?:again to )?interrupt", re.IGNORECASE)
# The squares that run along while it works. On a narrow screen the key hints cover "esc interrupt".
OPENCODE_WORKING = re.compile(r"^\s*[⬝■]{3,}")
OPENCODE_PANEL = re.compile(r"^\s*┃ ?")
PANEL_ROWS = 6
# The keys a question names in the last rows of its panel; on a narrow screen these are what is left of them.
PANEL_KEYS = re.compile(r"⇆|↑↓|\besc\b|\benter (?:submit|confirm|toggle)\b", re.IGNORECASE)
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


def opencode_question(rows: list[str]) -> list[str]:
    """The panel OpenCode puts in place of its prompt to ask something, or nothing.

    The prompt has the same bar at its left, but closes with a rule (╹▀▀▀…). So do
    prompts sent earlier and running tools, but those name no keys.
    """
    tail = bottom(rows, len(rows))
    end = next((i for i in range(len(tail) - 1, max(-1, len(tail) - 1 - PANEL_ROWS), -1)
                if OPENCODE_PANEL.match(tail[i]) or OPENCODE_RULE.match(tail[i])), None)
    if end is None or OPENCODE_RULE.match(tail[end]):
        return []
    start = end
    while start and OPENCODE_PANEL.match(tail[start - 1]):
        start -= 1
    return tail[start:end + 1] if PANEL_KEYS.search("\n".join(tail[max(start, end - 3):end + 1])) else []


def opencode_db() -> Path:
    """Where OpenCode 2 keeps its conversations."""
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / "opencode" / "opencode.db"


def _query(path: Path, sql: str, args: tuple) -> list[tuple]:
    """Read-only; nothing when the file is missing, busy or of another version."""
    try:
        db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []


def _object(raw: object) -> dict:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def _model(data: dict) -> tuple[str, str]:
    """The model as ``provider/model``, the form it is chosen in, and its variant."""
    ref = data.get("model")
    if not isinstance(ref, dict) or not ref.get("id"):
        return "", ""
    variant = str(ref.get("variant") or "")
    return "/".join(str(ref[key]) for key in ("providerID", "id") if ref.get(key)), "" if variant == "default" else variant


def _tools(part: dict) -> list[dict]:
    """A tool call; for ``execute``, which runs a script, the calls the script made."""
    state = part.get("state")
    state = state if isinstance(state, dict) else {}
    given, meta = state.get("input"), state.get("metadata")
    calls = meta.get("toolCalls") if isinstance(meta, dict) else None
    inner = [{"name": str(call["tool"]), "summary": tool_summary(str(call["tool"]), call.get("input"))}
             for call in calls if isinstance(call, dict) and call.get("tool")] if isinstance(calls, list) else []
    if inner:
        return inner
    name = str(part.get("name") or "tool")
    summary = tool_summary(name, given)
    if not summary and isinstance(given, dict):
        questions = given.get("questions")
        first = questions[0] if isinstance(questions, list) and questions else None
        text = given.get("code") or (first.get("question") if isinstance(first, dict) else None)
        summary = tool_summary(name, {"description": text})
    return [{"name": name, "summary": summary}]


def read_opencode_history(conversation: str, *, limit: int = 80, path: Path | None = None) -> list[dict]:
    path = path or opencode_db()
    limit = max(1, min(int(limit), 300))
    # One answer is a message for each round of tool calls, so read more than asked for.
    messages = _query(path, "SELECT id, type, time_created, data FROM session_message WHERE session_id = ?"
                            " AND type IN ('user', 'assistant', 'shell', 'compaction', 'idle')"
                            " ORDER BY seq DESC LIMIT ?", (conversation, limit * 5))[::-1]
    if not messages:
        return []
    parts: dict[str, list[dict]] = {}
    for message, data in _query(
            path, "SELECT message_id, data FROM session_part WHERE session_id = ? AND type IN ('text', 'tool')"
                  " AND message_id IN (SELECT id FROM session_message WHERE session_id = ? AND type = 'assistant'"
                  " ORDER BY seq DESC LIMIT ?) ORDER BY message_id, ordinal",
            (conversation, conversation, limit * 5)):
        parts.setdefault(message, []).append(_object(data))

    items: list[dict] = []

    def add(role: str, text: str, tools: list[dict], ts: str, **more) -> None:
        clipped, truncated = clip_history_text(text)
        items.append({"role": role, "text": clipped, "tools": tools, "ts": ts, "truncated": truncated, **more})

    for message, kind, created, raw in messages:
        data = _object(raw)
        ts = (datetime.fromtimestamp(created / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
              if isinstance(created, (int, float)) else "")
        if kind == "user":
            files = data.get("files")
            names = [f"[{file.get('name') or 'file'}]" for file in files if isinstance(file, dict)] if isinstance(files, list) else []
            text = "\n".join([str(data.get("text") or "").strip(), *names]).strip()
            if text:
                add("user", text, [], ts)
        elif kind == "shell":  # What the person ran with "!".
            add("user", f"!{data.get('command') or ''}", [], ts)
        elif kind == "compaction":
            if data.get("status") == "completed":
                add("system", "— conversation compacted —", [], ts)
        elif kind == "idle":
            failure = data.get("error")
            if data.get("outcome") == "failed":
                add("system", f"— failed: {failure.get('message') if isinstance(failure, dict) else 'unknown error'} —", [], ts)
        else:
            content = parts.get(message) or [part for part in data.get("content") or [] if isinstance(part, dict)]
            text = "\n\n".join(str(part["text"]).strip() for part in content
                               if part.get("type") == "text" and str(part.get("text") or "").strip())
            tools = [tool for part in content if part.get("type") == "tool" for tool in _tools(part)]
            if tools and not text and items and items[-1]["role"] == "assistant":
                items[-1]["tools"] += tools
                items[-1]["ts"] = ts
            elif text or tools:
                model, variant = _model(data)
                add("assistant", text, tools, ts, model=model, effort=variant)
    return items[-limit:]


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
    supports_history = True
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

    def transcript_path(self, conversation_id: str) -> Path | None:
        path = opencode_db()
        return path if valid_opencode(conversation_id) and path.is_file() else None

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return read_opencode_history(conversation_id, limit=limit, path=path)

    def model_used(self, conversation: str | None) -> tuple[str | None, str | None]:
        path = self.transcript_path(conversation) if conversation else None
        found = _query(path, "SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant'"
                             " ORDER BY seq DESC LIMIT 1", (conversation,)) if path else []
        model, variant = _model(_object(found[0][0])) if found else ("", "")
        return model or None, variant or None

    def dialog_excerpt(self, rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
        panel = opencode_question(rows)
        if not panel:
            return super().dialog_excerpt(rows, max_lines=max_lines)
        text = [OPENCODE_PANEL.sub("", row).rstrip() for row in panel]
        # A row with nothing but something far to the right: the sidebar of a wide screen.
        return "\n".join("" if row.startswith(" " * 40) else row for row in text).strip("\n")

    def screen_state(self, rows: list[str]) -> str:
        if opencode_dialog(rows) or opencode_question(rows):
            return "dialog"
        near = bottom(rows, 8)
        if OPENCODE_BUSY.search("\n".join(near)) or any(OPENCODE_WORKING.match(row) for row in near):
            return "busy"
        if opencode_prompt(rows):
            return "idle"
        return "dialog" if dialog("\n".join(bottom(rows, DIALOG_ROWS))) else "busy"

    def interrupt_sequences(self, seen_state: str) -> list[tuple[str, float]]:
        if seen_state == "busy":
            return [("\x1b", 0.0), ("\x1b", 0.15)]
        return [("\x1b", 0.0)]


OPENCODE = OpenCodeAdapter()
