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
# That row goes away while the answer is being written; the rows below the prompt tell then.
CODEX_WRITING = re.compile(r"(?:^|·)\s*esc to interrupt\b")
# The first start on Windows asks how to sandbox, and takes no prompt while it sets that up.
CODEX_WAIT = re.compile(r"^\s*› Input disabled\b")
# Ends a question: "Press enter to confirm or esc to cancel", "enter select · esc back".
CODEX_KEYS = re.compile(r"(?:^|·)\s*(?:press )?enter (?:to )?(?:select|confirm|continue|submit)\b",
                        re.IGNORECASE | re.MULTILINE)
CODEX_OPTION = re.compile(r"^\s*›\s*\d+\.\s", re.MULTILINE)
CODEX_HEADING = re.compile(r"^\s*(?:Would you like to|Do you want to|Do you trust|Set up the Codex)\b", re.IGNORECASE)
FOOTER_ROWS = 14  # Below the prompt: model, folder and title wrap on a narrow screen.
PLACEHOLDER = "AskCodextodoanything"  # At an empty prompt, without its spaces.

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


# What tells the footer under the prompt from anything else that may stand there.
FOOTER = re.compile(r"·|for shortcuts")
NOT_FOOTER = re.compile(r"^\s*[▸▾•◦✔✗■]\s|\besc (?:to )?(?:cancel|back|dismiss)\b", re.IGNORECASE | re.MULTILINE)


def prompt_box(rows: list[str]) -> tuple[int, int] | None:
    """The rows of Codex's prompt as (first, one after the last), or None while something else takes its place.

    Codex draws it between two rules or, when it knows the terminal's colours
    (a browser that shows it answers that question), as a shaded band: no rule
    then, just a blank row between the prompt and the footer.
    """
    tail = bottom(rows, len(rows))
    first = next((i for i in range(len(tail) - 1, -1, -1) if tail[i].startswith(MARK)), None)
    if first is None:
        return None
    below = tail[first + 1:]
    if any(ENTRY.match(row) for row in below) or CODEX_KEYS.search("\n".join(tail[first:])):
        return None  # A prompt sent earlier, or the options of a question.
    if first and RULE.match(tail[first - 1]):
        end = next((i for i, row in enumerate(below) if RULE.match(row)), None)
    else:
        end = next((i for i in range(len(below) - 1, -1, -1) if not below[i].strip()), None)
    if end is None or len(below) - end > FOOTER_ROWS:
        return None
    footer = "\n".join(below[end + 1:])
    if NOT_FOOTER.search(footer) or dialog(footer):
        return None  # A prompt just sent with its answer below, or a question.
    if not (first and RULE.match(tail[first - 1])) and not FOOTER.search(footer):
        return None  # Without the rules, only the footer shows that this is the prompt.
    return first, first + 1 + end


def prompt_rows(rows: list[str]) -> list[str] | None:
    box = prompt_box(rows)
    return None if box is None else [row.rstrip() for row in rows[box[0]:box[1]]]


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

    def own_conversation(self, conversation: str) -> bool:
        """Not a subagent's: Codex runs ``notify`` for those too."""
        path = codex_rollout(conversation)
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                meta = json.loads(file.readline())["payload"]
            return not isinstance(meta.get("source"), dict) and meta.get("thread_source") != "subagent"
        except (OSError, TypeError, ValueError, KeyError, AttributeError):
            return True

    def transcript_path(self, conversation_id: str) -> Path | None:
        return codex_rollout(conversation_id)

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return read_codex_history(conversation_id, limit=limit, path=path)

    def screen_state(self, rows: list[str]) -> str:
        box = prompt_box(rows)
        if box is None:
            tail = "\n".join(bottom(rows, DIALOG_ROWS))
            return ("dialog" if CODEX_KEYS.search(tail) or CODEX_OPTION.search(tail) or dialog(tail)
                    else "busy")
        first, end = box
        if CODEX_WAIT.match(rows[first]) or any(CODEX_WRITING.search(row) for row in rows[end:]):
            return "busy"
        above = rows[max(0, first - STATUS_ROWS):first]
        return "busy" if any(CODEX_BUSY.match(row) for row in above) else "idle"

    def prompt_holds(self, rows: list[str], text: str) -> bool | None:
        prompt = "".join("".join(prompt_rows(rows) or []).split()).removeprefix(MARK)
        lines = ["".join(line.split()) for line in text.splitlines() if line.strip()]
        if not lines or prompt in ("", PLACEHOLDER):
            return False
        # A long prompt scrolls, so either end will do; a very long one is folded.
        return prompt.startswith(lines[0][:20]) or prompt.endswith(lines[-1][-20:]) or "[PastedContent" in prompt

    def dialog_excerpt(self, rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
        """What is asked, not just the answers: from the heading, else below the conversation.

        The first heading on the screen, since the command below it may hold
        anything: rather some of the conversation too than a part of the command missing.
        """
        tail = bottom(rows, len(rows))
        start = next((i for i, row in enumerate(tail) if CODEX_HEADING.match(row)), None)
        if start is None:
            start = max((i + 1 for i, row in enumerate(tail) if ENTRY.match(row)), default=0)
        return "\n".join(row.rstrip() for row in tail[start:]).strip("\n")


CODEX = CodexAdapter()
