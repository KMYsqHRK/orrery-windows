"""Antigravity CLI (agy) adapter."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

from host.adapters.base import (
    AgentAdapter,
    DIALOG_ROWS,
    Launch,
    LaunchContext,
    MCP_NAME,
    MCP_SERVER,
    NO_WINDOW,
    bottom,
    clip_history_text,
    dialog,
    input_box,
    read_jsonl_history,
    tool_summary,
    valid_uuid,
)

if TYPE_CHECKING:
    from host.sessions import Agent, Manager

AFTER_ENTER = 30.0  # An agy conversation file appears within this many seconds of its first Enter.
# When two agy agents in the same folder have Enters within this many seconds
# of each other for the same new conversation file, treat the match as ambiguous
# rather than guessing.
AMBIGUOUS_ENTER = 1.0

AGY_IDLE_FOOTER = re.compile(r"^\s*\? for shortcuts")
AGY_BUSY = re.compile(r"esc to cancel", re.IGNORECASE)
AGY_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
# Terminal query replies that xterm.js may emit late (e.g. from a background
# tab) after agy has stopped expecting them, causing literal bytes like
# "2027;0$y" or "1u" to land in agy's prompt.
LATE_REPLIES = re.compile(r"\x1b\[\?[0-9;]*\$y|\x1b\[\?[0-9;]*u")


def _append_agy_record(items: list[dict], raw: str) -> None:
    raw = raw.strip()
    if not raw:
        return
    try:
        rec = json.loads(raw)
    except ValueError:
        return
    if not isinstance(rec, dict):
        return
    rec_type = rec.get("type")
    ts = str(rec.get("created_at") or "")
    tfields = rec.get("truncated_fields")
    content_truncated = isinstance(tfields, list) and "content" in tfields
    if rec_type == "USER_INPUT":
        content = rec.get("content")
        text = content.strip() if isinstance(content, str) else ""
        if not text:
            return
        extracted = [m.strip() for m in AGY_USER_REQUEST.findall(text) if m.strip()]
        if extracted:
            text = "\n\n".join(extracted)
        clipped, truncated = clip_history_text(text)
        items.append({"role": "user", "text": clipped, "tools": [], "ts": ts,
                      "truncated": truncated or content_truncated})
    elif rec_type == "PLANNER_RESPONSE":
        content = rec.get("content")
        text = content.strip() if isinstance(content, str) else ""
        tools: list[dict] = []
        raw_calls = rec.get("tool_calls")
        if isinstance(raw_calls, list):
            for call in raw_calls:
                if not isinstance(call, dict):
                    continue
                tname = str(call.get("name") or "tool")
                tools.append({"name": tname, "summary": tool_summary(tname, call.get("args"))})
        if not text and not tools:
            return
        model = str(rec.get("model") or "")
        if not text and tools and items and items[-1]["role"] == "assistant":
            items[-1]["tools"].extend(tools)
            items[-1]["model"] = model or items[-1].get("model", "")
            if ts:
                items[-1]["ts"] = ts
        else:
            clipped, truncated = clip_history_text(text) if text else ("", False)
            items.append({"role": "assistant", "text": clipped, "tools": tools, "ts": ts,
                          "truncated": truncated or content_truncated, "model": model})


def agy_brain() -> Path:
    configured = os.environ.get("ORRERY_AGY_BRAIN")
    if configured:
        return Path(configured)
    return Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "brain"


def agy_transcript(conversation_id: str) -> Path | None:
    """Return the JSONL transcript file for an Antigravity CLI conversation id, if any."""
    if not valid_uuid(conversation_id):
        return None
    path = agy_brain() / conversation_id.lower() / ".system_generated" / "logs" / "transcript.jsonl"
    return path if path.is_file() else None


def read_agy_history(conversation_id: str, *, limit: int = 80, path: Path | None = None) -> list[dict]:
    """Read recent user/assistant turns from an Antigravity CLI JSONL transcript incrementally."""
    transcript = path if path is not None else agy_transcript(conversation_id)
    return read_jsonl_history(transcript, _append_agy_record, limit=limit)


def agy_conversations() -> Path:
    configured = os.environ.get("ORRERY_AGY_CONVERSATIONS")
    if configured:
        return Path(configured)
    return Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "conversations"


def created(path: Path) -> float:
    st = path.stat()
    return getattr(st, "st_birthtime", st.st_ctime)  # st_ctime is the creation time on Windows.


def new_agy_conversations(since: float) -> list[tuple[str, float, Path]]:
    """(id, created, path) of conversation files created at or after ``since``."""
    found = []
    try:
        paths = list(agy_conversations().glob("*.db"))
    except OSError:
        return []
    for path in paths:
        if not valid_uuid(path.stem):
            continue
        try:
            when = created(path)
        except OSError:
            continue
        if when >= since:
            found.append((path.stem.lower(), when, path))
    return sorted(found, key=lambda item: item[1])


def folder_forms(cwd: str) -> list[bytes]:
    """How a folder appears in agy's records: a file URI, lower-cased, maybe percent-encoded."""
    path = os.path.normpath(cwd).replace("\\", "/")
    forms = {"file:///" + path, "file:///" + urllib.parse.quote(path, safe="/:")}
    return [form.lower().encode("utf-8") for form in forms]


def agy_workspace_is(path: Path, cwd: str) -> bool | None:
    """Whether the conversation's workspace is ``cwd``; None while it cannot be read yet."""
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            rows = db.execute("SELECT * FROM trajectory_metadata_blob").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    blob = b"".join(value for row in rows for value in row if isinstance(value, bytes)).lower()
    if not blob:
        return None
    # The folder must end where the URI ends: .../orrery must not match .../orrery-old.
    return any(re.search(re.escape(form) + rb"(?![\w.%-]|/[\w.%-])", blob) for form in folder_forms(cwd))


def hub_registration(listing: str, server: Path = MCP_SERVER) -> bool | str:
    """Read ``agy mcp list``: True if the hub is registered with this copy's
    mcp_server.py, "other" if it runs another one (say a copy that was moved
    or deleted), False if it is not registered."""
    for line in listing.splitlines():
        if line.split()[:1] == [MCP_NAME]:
            return True if os.path.normcase(str(server)) in os.path.normcase(line) else "other"
    return False


EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


def split_effort(model: str) -> tuple[str, str | None]:
    """agy names a model and its effort in one: gemini-x-high is gemini-x at high."""
    family, _, level = model.rpartition("-")
    return (family, level) if family and level in EFFORTS else (model, None)


def model_choices(listing: str) -> list[dict]:
    """The models in ``agy models``, each once with the efforts it comes in.

    One line each: the id, a tab and its display name, as in "Gemini X (High)".
    """
    found: dict[str, dict] = {}
    for line in listing.splitlines():
        name, tab, label = line.partition("\t")
        name, label = name.strip(), label.strip()
        if not tab or not name:
            continue
        family, effort = split_effort(name)
        if effort:
            label = re.sub(r"\s*\([^()]*\)$", "", label)
        choice = found.setdefault(family, dict(id=family, label=label or family, efforts=[]))
        if effort and effort not in choice["efforts"]:
            choice["efforts"].append(effort)
    for choice in found.values():
        choice["efforts"].sort(key=EFFORTS.index)
    return list(found.values())


class AgyAdapter(AgentAdapter):
    id = "agy"
    label = "Antigravity"
    engine_label = "ANTIGRAVITY"
    short_label = "AGY"
    chip_color = "#6f9bd1"
    chip_border = "rgb(111 155 209 / .45)"
    provider_badge = {
        "asset": "google",
        "label": "Gemini",
        "engine": "Antigravity",
        "compact": "AG",
    }
    exe_env = "ORRERY_AGY"
    supports_model = True
    model_placeholder = "Search models or type a name"
    efforts = ("low", "medium", "high")  # What its models have in common.
    known_efforts = EFFORTS  # The roster is read before `agy models` has answered.
    supports_history = True
    image_paste_key = "\x16"
    intercept_ctrl_v = False
    cli_exe_names = frozenset({"agy.exe"})
    client_keywords = ("antigravity", "agy", "jetski", "gemini")

    def __init__(self) -> None:
        self._models: list[dict] = []

    def available_models(self) -> list[dict]:
        return list(self._models)

    def refresh_models(self, *, runner=None) -> bool:
        """Ask ``agy models``, which goes online: 5 to 21 seconds when measured.

        A host that is stopped meanwhile waits for it, hence the short timeout.
        """
        exe = self.find_executable()
        if exe is None:
            return False
        run = runner or subprocess.run
        try:
            done = run([exe, "models"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=45, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return False
        found = model_choices(done.stdout) if done.returncode == 0 else []
        if found:
            self._models = found
        return bool(found)

    def clean_choice(self, model: object, effort: object) -> tuple[str | None, str | None]:
        name = self.clean_model(model)
        if name:
            # Given both, agy goes by the name and ignores --effort.
            name, named = split_effort(name)
            effort = effort or named
        return super().clean_choice(name, effort)

    def model_used(self, conversation: str | None) -> tuple[str | None, str | None]:
        model, effort = super().model_used(conversation)
        return split_effort(model) if model else (None, effort)

    def find_executable(self) -> str | None:
        found = super().find_executable()
        if found:
            return found
        default = Path.home() / ".gemini" / "bin" / "agy.exe"
        if default.is_file():
            return str(default)
        return None

    def build_launch(self, exe: str, ctx: LaunchContext) -> Launch:
        ctx.env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        settings = ctx.folder / "agy-settings.json"
        settings.write_text(json.dumps({"permissions": {"allow": [f"mcp({MCP_NAME}/*)"]}}),
                            encoding="utf-8")
        argv = [exe, "--settings", str(settings)]
        if ctx.resume and valid_uuid(ctx.conversation):
            argv += ["--conversation", ctx.conversation]
            conversation = ctx.conversation
        else:
            conversation = None  # Found once its file appears (track_conversations).
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.effort:
            argv += ["--effort", ctx.effort]
        return Launch(argv=argv + list(ctx.extra_args or []), env=ctx.env, conversation=conversation)

    def transcript_path(self, conversation_id: str) -> Path | None:
        return agy_transcript(conversation_id)

    def read_history(self, conversation_id: str, *, limit: int = 80,
                     path: Path | None = None) -> list[dict]:
        return read_agy_history(conversation_id, limit=limit, path=path)

    def screen_state(self, rows: list[str]) -> str:
        box = input_box(rows)
        if not box and dialog("\n".join(bottom(rows, DIALOG_ROWS))):
            return "dialog"
        footer = next((row for row in reversed(rows) if row.strip()), "")
        if AGY_BUSY.search(footer):
            return "busy"
        return "idle" if AGY_IDLE_FOOTER.match(footer) else "busy"

    def filter_viewer_input(self, data: str) -> str:
        return LATE_REPLIES.sub("", data)

    def track_conversations(self, manager: Manager) -> None:
        """Give each running Antigravity agent the conversation it just began.

        Blocking (file and SQLite reads): run it in an executor. Each unclaimed
        conversation file is matched to the running agent in the same folder
        whose Enter is closest to the file's creation time (within AFTER_ENTER).
        If two agents have Enters within AMBIGUOUS_ENTER of each other for the
        same file, the file is left unassigned rather than guessing.
        """
        from host import conversations as conv_mod

        running = [(manager.agents[key], s) for key, s in manager.sessions.items()
                   if key in manager.agents and s.program == self.id and s.status == "running"]
        if not running:
            return
        found = conv_mod.new_agy_conversations(min(s.started_ts or 0 for _, s in running) - 1)
        claimed = {a.conversation for a in manager.agents.values() if a.conversation}
        times = {cid: when for cid, when, _ in found}
        current_times = {agent.name.lower(): times.get(agent.conversation or "", 0.0)
                         for agent, _ in running}
        workspace_cache: dict[tuple[Path, str], bool | None] = {}

        def workspace_matches(path: Path, cwd: str) -> bool:
            cache_key = (path, os.path.normcase(cwd))
            if cache_key not in workspace_cache:
                workspace_cache[cache_key] = conv_mod.agy_workspace_is(path, cwd)
            return bool(workspace_cache[cache_key])

        for cid, when, path in found:  # Oldest first so each file pairs with its own Enter.
            if cid in claimed:
                continue
            candidates: list[tuple[float, Agent]] = []
            for agent, session in running:
                key = agent.name.lower()
                if when <= current_times[key] or when < (session.started_ts or 0) - 1:
                    continue
                deltas = [abs(when - enter) for enter in session.enters
                          if -2 <= when - enter <= conv_mod.AFTER_ENTER]
                if not deltas:
                    continue
                if workspace_matches(path, agent.cwd):
                    candidates.append((min(deltas), agent))
            if not candidates:
                continue
            candidates.sort(key=lambda item: item[0])
            if len(candidates) > 1 and (candidates[1][0] - candidates[0][0]) < AMBIGUOUS_ENTER:
                names = ", ".join(a.name for _, a in candidates[:2])
                print(f"conversation tracker: skipped ambiguous {cid} ({names})",
                      file=sys.stderr, flush=True)
                continue  # Too close to call between two agents in the same folder.
            chosen = candidates[0][1]
            manager.loop.call_soon_threadsafe(manager.conversation_seen, chosen.name, cid)
            claimed.add(cid)
            current_times[chosen.name.lower()] = when

    def hub_registered(self, *, runner=None) -> bool | str | None:
        """hub_registration of the installed agy; None when agy is missing or fails."""
        exe = self.find_executable()
        if exe is None:
            return None
        run = runner or subprocess.run
        try:
            out = run([exe, "mcp", "list"], capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=20,
                      creationflags=NO_WINDOW).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        return hub_registration(out)

    def register_hub(self, *, runner=None) -> str:
        exe = self.find_executable()
        if exe is None:
            raise FileNotFoundError("agy was not found")
        run = runner or subprocess.run
        done = run([exe, "mcp", "add", MCP_NAME, sys.executable, str(MCP_SERVER)],
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=30, creationflags=NO_WINDOW)
        if done.returncode != 0:
            raise RuntimeError((done.stderr or done.stdout).strip()[:500])
        return done.stdout.strip()


AGY = AgyAdapter()
