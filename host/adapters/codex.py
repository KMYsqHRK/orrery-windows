"""Codex (codex) CLI adapter."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from host.adapters.base import (
    AgentAdapter,
    DIALOG_ROWS,
    Launch,
    LaunchContext,
    MAX_CACHE_ENTRIES,
    MCP_NAME,
    NO_WINDOW,
    RULE,
    bottom,
    clip_history_text,
    dialog,
    read_jsonl_history,
    tool_summary,
    valid_uuid,
)

HOOK = Path(__file__).resolve().parent.parent / "hook.py"

MARK = "›"  # Opens the prompt, a sent prompt in the conversation, and the chosen option of a question.
# "• Working (4s • esc to interrupt)", a few rows above the prompt.
CODEX_BUSY = re.compile(r"^\s*\S .*\(.*\besc to interrupt\)")
STATUS_ROWS = 10
# The first start on Windows asks how to sandbox, and takes no prompt while it sets that up.
CODEX_WAIT = re.compile(r"^\s*› Input disabled\b")
CODEX_DIALOG = re.compile(r"\benter (?:to )?(?:select|confirm|continue|submit)\b|\besc (?:to )?(?:back|cancel|go back)\b"
                          r"|^\s*›\s*\d+\.\s", re.IGNORECASE | re.MULTILINE)

# An entry of the conversation, as opposed to the question below it.
# Only in the first column: a command that is asked about is indented and may hold anything.
ENTRY = re.compile(r"[•◦✔✗■▸▾]\s|›\s(?!\s*\d+\.\s)")

_CACHE_LOCK = threading.Lock()
_ROLLOUTS: dict[str, Path] = {}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_rollout(conversation: str) -> Path | None:
    """The JSONL file of a Codex session, if any: sessions/2026/12/31/rollout-<time>-<id>.jsonl."""
    if not valid_uuid(conversation):
        return None
    key = conversation.lower()
    with _CACHE_LOCK:
        cached = _ROLLOUTS.get(key)
    if cached is not None and cached.is_file():
        return cached
    for path in (codex_home() / "sessions").glob(f"*/*/*/rollout-*-{key}.jsonl"):
        with _CACHE_LOCK:
            if len(_ROLLOUTS) >= MAX_CACHE_ENTRIES:
                _ROLLOUTS.pop(next(iter(_ROLLOUTS)))
            _ROLLOUTS[key] = path
        return path
    return None


def _texts(content: object) -> str:
    if not isinstance(content, list):
        return ""
    parts = [str(block.get("text") or "").strip() for block in content if isinstance(block, dict)]
    return "\n\n".join(part for part in parts if part)


def _tool(payload: dict) -> dict | None:
    kind = payload.get("type")
    if kind not in ("function_call", "custom_tool_call", "web_search_call"):
        return None
    name = str(payload.get("name") or kind.removesuffix("_call"))
    if payload.get("namespace"):
        name = f"{payload['namespace']}.{name}"
    try:
        given = json.loads(payload.get("arguments") or "{}")
    except (TypeError, ValueError):
        given = {}
    if isinstance(given, dict) and isinstance(given.get("cmd"), str):
        given = {"command": given["cmd"]}
    return {"name": name, "summary": tool_summary(name, given)}


def _append_record(items: list[dict], raw: str) -> None:
    try:
        record = json.loads(raw)
    except ValueError:
        return
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict):
        return
    ts = str(record.get("timestamp") or "")
    kind = record.get("type")

    def add(role: str, text: str, tools: list[dict], **more) -> None:
        clipped, truncated = clip_history_text(text)
        items.append({"role": role, "text": clipped, "tools": tools, "ts": ts, "truncated": truncated, **more})

    if kind == "compacted":
        add("system", "— conversation compacted —", [])
    elif kind == "turn_context":
        # Which model answers from here on; the answers themselves do not say.
        add("model", "", [], model=str(payload.get("model") or ""), effort=str(payload.get("effort") or ""))
    elif kind == "event_msg" and payload.get("type") == "item_completed":
        # What the person typed. The "user" messages sent to the model also hold Codex's own notes.
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "UserMessage":
            text = _texts(item.get("content"))
            if text:
                add("user", text, [])
    elif kind == "response_item":
        tool = _tool(payload)
        text = (_texts(payload.get("content"))
                if payload.get("type") == "message" and payload.get("role") == "assistant" else "")
        if tool is None and not text:
            return
        if tool and items and items[-1]["role"] == "assistant":
            items[-1]["tools"].append(tool)
            items[-1]["ts"] = ts or items[-1]["ts"]
            return
        now = next((item for item in reversed(items) if item.get("model")), {})
        add("assistant", text, [tool] if tool else [],
            model=now.get("model", ""), effort=now.get("effort", ""))


def read_codex_history(conversation: str, *, limit: int = 80, path: Path | None = None) -> list[dict]:
    found = read_jsonl_history(path or codex_rollout(conversation), _append_record, limit=300)
    return [item for item in found if item["role"] != "model"][-max(1, limit):]


def prompt_top(rows: list[str]) -> int | None:
    """The row of the rule above Codex's prompt, or None while something else takes its place."""
    rules = [i for i, row in enumerate(rows) if RULE.match(row)]
    for top, end in reversed(list(zip(rules, rules[1:]))):
        if end > top + 1 and rows[top + 1].lstrip().startswith(MARK):
            return top
    return None


def prompt_rows(rows: list[str]) -> list[str] | None:
    top = prompt_top(rows)
    if top is None:
        return None
    end = next(i for i in range(top + 1, len(rows)) if RULE.match(rows[i]))
    return [row.rstrip() for row in rows[top + 1:end]]


def native_exe(shim: str) -> str:
    """npm's ``codex.cmd`` starts a Node script that starts the real program: find that one."""
    package = Path(shim).parent / "node_modules" / "@openai"
    if shim.lower().endswith((".cmd", ".bat")) and package.is_dir():
        return str(next(package.rglob("codex.exe"), shim))
    return shim


class CodexAdapter(AgentAdapter):
    id = "codex"
    label = "Codex"
    engine_label = "CODEX"
    short_label = "CODEX"
    chip_color = "#d98fb0"
    chip_border = "rgb(217 143 176 / .45)"
    provider_badge = {
        "asset": None,
        "label": "Codex",
        "engine": "Codex",
        "compact": "CX",
    }
    exe_env = "ORRERY_CODEX"
    supports_model = True
    model_placeholder = "Search models or type a name"
    model_hint = "A model of another provider needs that provider in Codex's config.toml."
    efforts = ("low", "medium", "high")
    known_efforts = ("minimal", "low", "medium", "high", "xhigh", "max")
    supports_history = True
    cli_exe_names = frozenset({"codex.exe"})
    client_keywords = ("codex",)

    def __init__(self) -> None:
        self._models: list[dict] = []

    def find_executable(self) -> str | None:
        found = super().find_executable()
        return native_exe(found) if found else None

    def available_models(self) -> list[dict]:
        return list(self._models)

    def refresh_models(self, *, runner=None) -> bool:
        exe = self.find_executable()
        if exe is None:
            return False
        run = runner or subprocess.run
        try:
            done = run([exe, "debug", "models"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=45, creationflags=NO_WINDOW)
            listed = json.loads(done.stdout)["models"] if done.returncode == 0 else []
            found = [dict(id=m["slug"], label=m.get("display_name") or m["slug"],
                          efforts=[level["effort"] for level in m.get("supported_reasoning_levels") or []])
                     for m in listed if m.get("visibility") == "list"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            return False
        if found:
            self._models = found
        return bool(found)

    def build_launch(self, exe: str, ctx: LaunchContext) -> Launch:
        def config(key: str, value: object) -> list[str]:
            return ["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"]  # Also valid TOML.

        server = f"mcp_servers.{MCP_NAME}"
        # --no-daemon: the shared background server would give every agent the same mail identity.
        argv = [exe, "--no-daemon",
                *config(f"{server}.command", sys.executable),
                *config(f"{server}.args", ctx.server_args),
                *config(f"{server}.default_tools_approval_mode", "approve")]
        if ctx.host_url:
            # Run after each answer, with the conversation's id.
            argv += config("notify", [sys.executable, str(HOOK)])
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.effort:
            argv += config("model_reasoning_effort", ctx.effort)
        argv += list(ctx.extra_args or [])
        conversation = None  # Known once Codex has answered (notify).
        if ctx.resume and codex_rollout(ctx.conversation or ""):
            conversation = ctx.conversation
            argv += ["resume", conversation]
        return Launch(argv=argv, env=ctx.env, conversation=conversation)

    def transcript_path(self, conversation_id: str) -> Path | None:
        return codex_rollout(conversation_id)

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return read_codex_history(conversation_id, limit=limit, path=path)

    def screen_state(self, rows: list[str]) -> str:
        top = prompt_top(rows)
        if top is None:
            tail = "\n".join(bottom(rows, DIALOG_ROWS))
            return "dialog" if CODEX_DIALOG.search(tail) or dialog(tail) else "busy"
        if CODEX_WAIT.match(rows[top + 1]):
            return "busy"
        above = rows[max(0, top - STATUS_ROWS):top]
        return "busy" if any(CODEX_BUSY.match(row) for row in above) else "idle"

    def prompt_holds(self, rows: list[str], text: str) -> bool | None:
        prompt = "".join("".join(prompt_rows(rows) or []).split())
        lines = ["".join(line.split()) for line in text.splitlines() if line.strip()]
        # A long prompt scrolls, so either end will do; a very long one is folded.
        return bool(lines) and (lines[0][:20] in prompt or lines[-1][-20:] in prompt or "[PastedContent" in prompt)

    def dialog_excerpt(self, rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
        """Everything below the last entry of the conversation: what is asked, not just the answers."""
        tail = bottom(rows, len(rows))
        entries = [i for i, row in enumerate(tail) if ENTRY.match(row)]
        return "\n".join(tail[i].rstrip() for i in range(entries[-1] + 1 if entries else 0, len(tail))).strip("\n")


CODEX = CodexAdapter()
