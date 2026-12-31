"""Claude Code (claude) CLI adapter."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

from host.adapters.base import (
    AgentAdapter,
    DIALOG_ROWS,
    Launch,
    LaunchContext,
    MAX_CACHE_ENTRIES,
    MCP_NAME,
    bottom,
    clip_history_text,
    dialog,
    input_box,
    read_jsonl_history,
    tool_summary,
    valid_uuid,
)

HOOK = Path(__file__).resolve().parent.parent / "hook.py"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
HOOK_GRACE = 15.0  # Claude without any hook by then: fall back to the screen.
STUCK_BUSY = 30.0  # Claude busy by hook but quiet at its prompt this long: idle.

CLAUDE_BUSY = re.compile(r"esc to interrupt", re.IGNORECASE)
INTERNAL_USER_TAG = re.compile(
    r"^\s*<(?:command-name|command-message|command-args|local-command-stdout|local-command-caveat)\b",
    re.DOTALL,
)

_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_PATHS: dict[str, Path] = {}


def claude_projects() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return Path(base) / "projects"


def claude_transcript(session_id: str) -> Path | None:
    """Return the JSONL transcript file for a Claude Code session id, if any."""
    if not valid_uuid(session_id):
        return None
    key = session_id.lower()
    with _CACHE_LOCK:
        cached = _TRANSCRIPT_PATHS.get(key)
    if cached is not None and cached.is_file():
        return cached
    for path in claude_projects().glob(f"*/{session_id}.jsonl"):
        if path.is_file():
            with _CACHE_LOCK:
                if len(_TRANSCRIPT_PATHS) >= MAX_CACHE_ENTRIES:
                    _TRANSCRIPT_PATHS.pop(next(iter(_TRANSCRIPT_PATHS)))
                _TRANSCRIPT_PATHS[key] = path
            return path
    return None


def claude_saved(session_id: str) -> bool:
    """Whether Claude Code has a transcript for this id, so ``--resume`` can open it."""
    return claude_transcript(session_id) is not None


def _append_record(items: list[dict], raw: str) -> None:
    raw = raw.strip()
    if not raw:
        return
    try:
        rec = json.loads(raw)
    except ValueError:
        return
    if not isinstance(rec, dict) or rec.get("isMeta") or rec.get("isSidechain"):
        return
    ts = str(rec.get("timestamp") or "")
    if rec.get("isCompactSummary"):
        items.append({"role": "system", "text": "— conversation compacted —", "tools": [], "ts": ts, "truncated": False})
        return
    rec_type = rec.get("type")
    if rec_type not in ("user", "assistant"):
        return
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return
    content = msg.get("content")
    if rec_type == "user":
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            parts = [
                str(b.get("text", "")).strip()
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            text = "\n".join(p for p in parts if p)
        else:
            text = ""
        if not text or INTERNAL_USER_TAG.match(text):
            return
        clipped, truncated = clip_history_text(text)
        items.append({"role": "user", "text": clipped, "tools": [], "ts": ts, "truncated": truncated})
    else:
        texts: list[str] = []
        tools: list[dict] = []
        if isinstance(content, str):
            if content.strip():
                texts.append(content.strip())
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = str(block.get("text", "")).strip()
                    if t:
                        texts.append(t)
                elif btype == "tool_use":
                    tname = str(block.get("name") or "tool")
                    tools.append({"name": tname, "summary": tool_summary(tname, block.get("input"))})
        text = "\n\n".join(texts)
        if not text and not tools:
            return
        model = str(msg.get("model") or "")
        if model.startswith("<"):
            model = ""  # "<synthetic>": Claude Code wrote this itself, an error say.
        effort = str(rec.get("effort") or "")
        if not text and tools and items and items[-1]["role"] == "assistant":
            items[-1]["tools"].extend(tools)
            if model:
                items[-1].update(model=model, effort=effort)
            if ts:
                items[-1]["ts"] = ts
        else:
            clipped, truncated = clip_history_text(text) if text else ("", False)
            items.append({"role": "assistant", "text": clipped, "tools": tools, "ts": ts,
                          "truncated": truncated, "model": model, "effort": effort})


def read_claude_history(session_id: str, *, limit: int = 80, path: Path | None = None) -> list[dict]:
    """Read recent user/assistant turns from a Claude Code JSONL transcript incrementally."""
    transcript = path if path is not None else claude_transcript(session_id)
    return read_jsonl_history(transcript, _append_record, limit=limit)


# Claude Code resolves these to the latest model of each family, so the list does not age.
MODEL_ALIASES = ("fable", "opus", "sonnet", "haiku")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Claude Code cannot list its models, so these are kept by hand; one that is
# missing can be typed in. Each with the efforts it takes.
MODEL_VERSIONS = {
    **dict.fromkeys(("claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
                     "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7"), EFFORTS),
    "claude-opus-4-6": ("low", "medium", "high", "max"),
    **dict.fromkeys(("claude-sonnet-5-6", "claude-sonnet-5-5", "claude-sonnet-5"), EFFORTS),
    "claude-sonnet-4-6": ("low", "medium", "high", "max"),
    "claude-haiku-5-5": EFFORTS,
    "claude-haiku-4-5": (),
}


def version_label(model: str) -> str:
    """claude-opus-5-5 is Opus 5.5."""
    family, _, version = model.removeprefix("claude-").partition("-")
    return f"{family.capitalize()} {version.replace('-', '.')}"


class ClaudeAdapter(AgentAdapter):
    id = "claude"
    label = "Claude Code"
    engine_label = "CLAUDE"
    short_label = "CLAUDE"
    chip_color = "#5fb3a3"
    chip_border = "rgb(95 179 163 / .45)"
    provider_badge = {
        "asset": "anthropic",
        "label": "Claude",
        "engine": "Claude Code",
        "compact": "CL",
    }
    exe_env = "ORRERY_CLAUDE"
    supports_model = True
    model_placeholder = "Search models or type a full name (claude-…)"
    model_hint = "(latest) moves to the newest model of its family by itself."
    efforts = EFFORTS
    supports_history = True
    image_paste_key = "\x1bv"
    intercept_ctrl_v = True
    cli_exe_names = frozenset({"claude.exe"})
    client_keywords = ("claude",)

    def available_models(self) -> list[dict]:
        return ([dict(id=name, label=f"{name.capitalize()} (latest)", efforts=list(EFFORTS)) for name in MODEL_ALIASES]
                + [dict(id=name, label=version_label(name), efforts=list(efforts))
                   for name, efforts in MODEL_VERSIONS.items()])

    def build_launch(self, exe: str, ctx: LaunchContext) -> Launch:
        mcp = ctx.folder / "mcp.json"
        mcp.write_text(json.dumps({"mcpServers": {MCP_NAME: {
            "type": "stdio", "command": sys.executable, "args": ctx.server_args}}}), encoding="utf-8")
        argv = [exe, "--mcp-config", str(mcp), "--allowedTools", f"mcp__{MCP_NAME}"]
        if ctx.host_url:
            # Hooks report idle/busy to the host. Forward slashes and quotes
            # work in both Git Bash and cmd, which Claude may use for hooks.
            command = f'"{Path(sys.executable).as_posix()}" "{HOOK.as_posix()}"'
            hooks = {event: [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]
                     for event in HOOK_EVENTS}
            settings = ctx.folder / "claude-settings.json"
            settings.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
            argv += ["--settings", str(settings)]
        conversation = ctx.conversation
        if ctx.resume and claude_saved(conversation or ""):
            argv += ["--resume", conversation]
        else:
            # Claude saves nothing until the first prompt, so an id that was
            # never used is simply given again.
            if not (ctx.resume and valid_uuid(conversation)):
                conversation = str(uuid.uuid4())
            argv += ["--session-id", conversation]
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.effort:
            argv += ["--effort", ctx.effort]
        return Launch(argv=argv + list(ctx.extra_args or []), env=ctx.env, conversation=conversation)

    def transcript_path(self, conversation_id: str) -> Path | None:
        return claude_transcript(conversation_id)

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return read_claude_history(conversation_id, limit=limit, path=path)

    def screen_state(self, rows: list[str]) -> str:
        box = input_box(rows)
        if not box and dialog("\n".join(bottom(rows, DIALOG_ROWS))):
            return "dialog"
        if CLAUDE_BUSY.search("\n".join(rows)):
            return "busy"
        return "idle" if box else "unclear"

    def resolve_activity(self, *, seen: str, now: float, hold_until: float,
                         last_output: float, started_ts: float | None,
                         hook_state: str | None) -> str:
        quiet = now - last_output
        if seen == "dialog":
            return "attention"  # A question for the person; never type into it.
        if now < hold_until or seen == "busy":
            return "busy"
        if hook_state == "busy" and quiet < STUCK_BUSY:
            # No Stop yet. An interrupted turn sends none, so a long-quiet
            # prompt counts as idle after STUCK_BUSY seconds.
            return "busy"
        if hook_state is None and now - (started_ts or now) < HOOK_GRACE:
            return "starting"  # Give SessionStart its chance before trusting the screen.
        if seen == "unclear" and hook_state != "idle":
            # Claude shows neither its busy marker nor its prompt: only a
            # Stop (or SessionStart) hook may call that idle.
            return "busy"
        return "idle"


CLAUDE = ClaudeAdapter()
