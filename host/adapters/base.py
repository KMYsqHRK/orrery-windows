"""Common interface and shared helpers for agent CLI adapters.

Kept free of third-party imports so ``hub/mcp_server.py`` (which runs under
standard-library Python alone) can import adapter metadata and MCP matching
rules directly.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from host.sessions import Manager

WINDOWS = Path(__file__).resolve().parent.parent.parent
MCP_SERVER = WINDOWS / "hub" / "mcp_server.py"
MCP_NAME = "orrery-hub"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

UUID_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.I)
MAX_HISTORY_TEXT = 20_000
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_CACHE_ENTRIES = 32
MAX_MODEL_LEN = 200

# Shared screen-parsing patterns for rule/prompt-box CLIs (Claude Code, Antigravity)
# and generic confirmation dialogs.
DIALOG = re.compile(
    r"Enter to confirm|enter Confirm|↑/↓ Navigate|Do you want to|Do you trust"
    r"|trust this folder|\(y/n\)|^\s*[❯>]\s*\d+\.\s", re.IGNORECASE | re.MULTILINE)
RULE = re.compile(r"^\s*─{8,}\s*$")
PROMPT_MARKS = ("❯", ">")
BOX_ROWS = 12     # The input box sits within this many rows of the bottom.
BOX_HEIGHT = 10   # Rule to rule: a prompt of several lines makes the box taller.
DIALOG_ROWS = 20  # A dialog's question and options sit this close to the bottom.
DIALOG_TOP_BORDER = re.compile(r"^\s*(?:─{8,}|[╭┌][─━]{4,})")
_OPTION_LINE = re.compile(r"^\s*(?:[❯>]\s|\d+\.\s)")
_QUESTION_LINE = re.compile(r"[?？]\s*$|Do you want|\(y/n\)", re.IGNORECASE)


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    conversation: str | None = None  # The conversation this run opens, when known up front.


@dataclass
class LaunchContext:
    name: str
    folder: Path
    env: dict[str, str]
    server_args: list[str]
    resume: bool = False
    conversation: str | None = None
    model: str | None = None
    effort: str | None = None
    hub_db: str | None = None
    host_url: str | None = None
    host_token: str | None = None
    extra_args: list[str] | None = None


def resolve_launcher(path: str) -> str:
    """npm's ``.cmd`` shims only forward to a native exe; start that exe directly.

    ConPTY needs a real executable: a batch file would put cmd.exe between
    the terminal and the agent.
    """
    if not path.lower().endswith((".cmd", ".bat")):
        return path
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return path
    match = re.search(r'"%dp0%\\?([^"%]+?\.exe)"', text, re.IGNORECASE)
    if match:
        target = Path(path).parent / match[1]
        if target.is_file():
            return str(target)
    return path


def valid_uuid(conversation: object) -> bool:
    return isinstance(conversation, str) and bool(UUID_ID.match(conversation))


def bottom(rows: list[str], count: int) -> list[str]:
    """The last ``count`` rows above any blank rows at the very bottom."""
    end = len(rows)
    while end and not rows[end - 1].strip():
        end -= 1
    return rows[max(0, end - count):end]


def dialog(text: str) -> bool:
    return bool(DIALOG.search(text))


def input_box(rows: list[str]) -> bool:
    """The CLI's input box near the bottom: a rule, a line opening with the
    prompt mark, and a closing rule below it.

    Requiring both rules keeps an earlier prompt in the scrollback (which
    Antigravity draws under a rule of its own), or a ">" in the agent's
    output, from passing for the live prompt.
    """
    tail = bottom(rows, BOX_ROWS)  # A short screen leaves blank rows under the box.
    for top, row in enumerate(tail[:-2]):
        if RULE.match(row) and tail[top + 1].lstrip().startswith(PROMPT_MARKS):
            if any(RULE.match(below) for below in tail[top + 2:top + 1 + BOX_HEIGHT]):
                return True
    return False


def default_dialog_excerpt(rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
    """Plain-text excerpt of the confirmation dialog near the bottom of the screen."""
    tail = bottom(rows, max_lines)
    # Trim any older transcript lines above the dialog's top border.
    trimmed = False
    for i in range(len(tail) - 1, -1, -1):
        if not DIALOG_TOP_BORDER.match(tail[i]):
            continue
        below = tail[i + 1:]
        first_non_empty = next((line.lstrip() for line in below if line.strip()), "")
        # Antigravity draws a horizontal rule above each user prompt ("> ...");
        # skip rules that belong to a past user turn rather than the dialog.
        if first_non_empty.startswith(PROMPT_MARKS):
            continue
        if not below or not dialog("\n".join(below)):
            continue
        # Don't cut below the question if the question itself sits just above this rule
        # and there is no question line below it.
        below_has_q = any(
            _QUESTION_LINE.search(line.strip(" │")) and not _OPTION_LINE.match(line.strip(" │"))
            for line in below
        )
        above = [line.strip() for line in tail[max(0, i - 3):i] if line.strip()]
        if not below_has_q and any(_QUESTION_LINE.search(line) for line in above):
            continue
        tail = below
        trimmed = True
        break
    if not trimmed:
        # No dedicated dialog border: start at the paragraph containing the question.
        q_idx = -1
        for i in range(len(tail) - 1, -1, -1):
            stripped = tail[i].strip(" │")
            if not stripped or _OPTION_LINE.match(stripped):
                continue
            if _QUESTION_LINE.search(stripped):
                q_idx = i
                break
        if q_idx >= 0:
            para = q_idx
            while para > 0 and tail[para - 1].strip() and not DIALOG_TOP_BORDER.match(tail[para - 1]):
                if tail[para - 1].lstrip().startswith(PROMPT_MARKS):
                    break
                para -= 1
            tail = tail[para:]
    start = 0
    while start < len(tail) and not tail[start].strip():
        start += 1
    return "\n".join(line.rstrip() for line in tail[start:])


@dataclass
class _HistoryCache:
    mtime_ns: int
    size: int
    offset: int
    items: list[dict] = field(default_factory=list)


_CACHE_LOCK = threading.Lock()
_HISTORY_CACHE: dict[Path, _HistoryCache] = {}


def tool_summary(name: str, tool_input: object) -> str:
    if not isinstance(tool_input, dict):
        return ""
    # Support both snake_case (Claude Code) and PascalCase/camelCase (Antigravity) arg keys.
    lower_map = {str(k).lower(): v for k, v in tool_input.items()}
    for key in ("toolsummary", "file_path", "path", "commandline", "command",
                "pattern", "query", "subject", "url", "description"):
        val = lower_map.get(key)
        if isinstance(val, str) and val.strip():
            line = val.strip().splitlines()[0]
            return line[:120] + ("…" if len(line) > 120 else "")
    return ""


def clip_history_text(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_HISTORY_TEXT:
        return text, False
    return text[:MAX_HISTORY_TEXT] + "\n…(truncated)", True


def read_jsonl_history(transcript: Path | None, append_fn: Callable[[list[dict], str], None],
                       *, limit: int = 80) -> list[dict]:
    """Read recent turns from a JSONL transcript incrementally with stat caching."""
    if transcript is None:
        return []
    try:
        st = transcript.stat()
    except OSError:
        return []
    limit = max(1, min(int(limit), 300))

    with _CACHE_LOCK:
        cached = _HISTORY_CACHE.get(transcript)
        if cached is not None and cached.mtime_ns == st.st_mtime_ns and cached.size == st.st_size:
            return [dict(item, tools=list(item["tools"])) for item in cached.items[-limit:]]
        if cached is not None and st.st_size >= cached.offset and cached.offset > 0:
            start_offset = cached.offset
            tail_seek = False
            items = [dict(item, tools=list(item["tools"])) for item in cached.items]
        else:
            start_offset = max(0, st.st_size - MAX_TAIL_BYTES)
            tail_seek = start_offset > 0
            items = []

    try:
        with transcript.open("rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
                if tail_seek:
                    # Tail-seek landed mid-line: discard the partial first line.
                    fh.readline()
            new_offset = fh.tell()
            while True:
                line = fh.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace")
                if not line.endswith(b"\n"):
                    # Partial trailing line still being written: only consume if complete JSON.
                    try:
                        json.loads(decoded)
                    except ValueError:
                        break
                new_offset = fh.tell()
                append_fn(items, decoded)
    except OSError:
        return []

    if len(items) > 400:
        items = items[-400:]

    with _CACHE_LOCK:
        if len(_HISTORY_CACHE) >= MAX_CACHE_ENTRIES and transcript not in _HISTORY_CACHE:
            _HISTORY_CACHE.pop(next(iter(_HISTORY_CACHE)))
        _HISTORY_CACHE[transcript] = _HistoryCache(
            mtime_ns=st.st_mtime_ns, size=st.st_size, offset=new_offset, items=items,
        )
    return [dict(item, tools=list(item["tools"])) for item in items[-limit:]]


class AgentAdapter:
    """Base class for a supported agent CLI."""

    id: str = ""
    label: str = ""
    engine_label: str = ""
    short_label: str = ""
    chip_color: str = ""
    chip_border: str = ""
    provider_badge: dict = {}
    exe_env: str = ""
    supports_model: bool = False
    model_placeholder: str = ""
    model_hint: str = ""
    # How hard the CLI can be told to think, for its default model and one it does not list.
    efforts: tuple[str, ...] = ()
    # What else is accepted for a model it does not list (yet), where that is more.
    known_efforts: tuple[str, ...] = ()
    supports_history: bool = False
    image_paste_key: str | None = None
    intercept_ctrl_v: bool = False
    cli_exe_names: frozenset[str] = frozenset()
    client_keywords: tuple[str, ...] = ()

    # Metadata -----------------------------------------------------------

    def to_metadata(self, *, available: bool | None = None) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "engine_label": self.engine_label,
            "short_label": self.short_label,
            "chip_color": self.chip_color,
            "chip_border": self.chip_border,
            "provider_badge": dict(self.provider_badge),
            "supports_model": self.supports_model,
            "model_placeholder": self.model_placeholder,
            "model_hint": self.model_hint,
            "models": self.available_models() if self.supports_model else [],
            "efforts": list(self.efforts),
            "supports_history": self.supports_history,
            "image_paste_key": self.image_paste_key,
            "intercept_ctrl_v": self.intercept_ctrl_v,
            "available": (self.find_executable() is not None) if available is None else available,
        }

    # Detection, launch & configuration ----------------------------------

    def find_executable(self) -> str | None:
        if self.exe_env:
            override = os.environ.get(self.exe_env)
            if override:
                return override if Path(override).is_file() else None
        found = shutil.which(self.id)
        if found:
            return resolve_launcher(found)
        return None

    def build_launch(self, exe: str, ctx: LaunchContext) -> Launch:
        raise NotImplementedError

    def available_models(self) -> list[dict]:
        """The models to choose from: ``id``, ``label`` and the ``efforts`` each takes.

        Must not block (every state poll reads it).
        """
        return []

    def refresh_models(self) -> bool:
        """Fetch what available_models() gives, where that takes a while. Blocking.

        False if it failed and is worth another try later.
        """
        return True

    def clean_model(self, model: object) -> str | None:
        if not self.supports_model or not isinstance(model, str):
            return None
        text = model.strip()
        if not text:
            return None
        if len(text) > MAX_MODEL_LEN:
            raise ValueError(f"model name must be at most {MAX_MODEL_LEN} characters")
        if text.startswith("-") or not text.isprintable():
            raise ValueError("model name must not start with '-' or hold control characters")
        return text

    def clean_choice(self, model: object, effort: object) -> tuple[str | None, str | None]:
        """The model and effort to start the CLI with, each None for its default."""
        name = self.clean_model(model)
        level = effort.strip().lower() if isinstance(effort, str) else ""
        if not level:
            return name, None
        listed = next((m for m in self.available_models() if m["id"] == name), None) if name else None
        allowed = listed["efforts"] if listed else self.known_efforts or self.efforts
        if level not in allowed:
            raise ValueError(f"effort for {name or self.label} must be one of {', '.join(allowed)}" if allowed
                             else f"{name or self.label} has no effort to choose")
        return name, level

    def model_used(self, conversation: str | None) -> tuple[str | None, str | None]:
        """Model and effort of the latest answer in the conversation, as far as
        its transcript tells. Blocking."""
        path = self.transcript_path(conversation) if self.supports_history and conversation else None
        if path is None:
            return None, None
        items = self.read_history(conversation, limit=300, path=path)
        return next(((item["model"], item.get("effort") or None)
                     for item in reversed(items) if item.get("model")), (None, None))

    # Conversations, history & background tracking -----------------------

    def valid_conversation(self, conversation: object) -> bool:
        return valid_uuid(conversation)

    def own_conversation(self, conversation: str) -> bool:
        """Whether it is the agent's, not one of a helper it started."""
        return True

    def normalize_conversation(self, conversation: str) -> str:
        return conversation.lower() if valid_uuid(conversation) else conversation

    def transcript_path(self, conversation_id: str) -> Path | None:
        return None

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return []

    def track_conversations(self, manager: Manager) -> None:
        return None

    # Screen state & terminal control ------------------------------------

    def screen_state(self, rows: list[str]) -> str:
        raise NotImplementedError

    def dialog_excerpt(self, rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
        return default_dialog_excerpt(rows, max_lines=max_lines)

    def prompt_holds(self, rows: list[str], text: str) -> bool | None:
        """Whether ``text`` stands at the prompt, for a CLI that takes a while to show
        what is pasted and swallows an Enter that comes too soon. None: no need to look."""
        return None

    def filter_viewer_input(self, data: str) -> str:
        return data

    def interrupt_sequences(self, seen_state: str) -> list[tuple[str, float]]:
        """List of ``(sequence, delay_before_seconds)`` to stop the current turn."""
        return [("\x1b", 0.0)]

    def resolve_activity(self, *, seen: str, now: float, hold_until: float,
                         last_output: float, started_ts: float | None,
                         hook_state: str | None) -> str:
        if seen == "dialog":
            return "attention"  # A question for the person; never type into it.
        if now < hold_until or seen == "busy":
            return "busy"
        if seen == "unclear" and hook_state != "idle":
            return "busy"
        return "idle"

    # MCP identification -------------------------------------------------

    def matches_client(self, client_name: str) -> bool:
        lower = (client_name or "").lower()
        return any(word in lower for word in self.client_keywords)
