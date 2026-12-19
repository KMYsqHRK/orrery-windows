"""Which conversation each agent is in, so RESUME reopens that one and no other.

``claude --continue`` and ``agy --continue`` reopen the newest conversation
in the folder, which can be someone else's: a Claude Code panel in VS Code
working in the same repository, or another agent there. Resumed that way,
the agent would carry on that conversation as if it were its own. So the
host keeps each agent's conversation id in the roster and resumes by id.

- Claude Code: the host picks the id (``--session-id``) at the first start;
  the SessionStart hook reports the new one after ``/clear`` or ``/resume``.
- Antigravity has no hooks and no way to choose the id. It keeps one SQLite
  file per conversation, named by its id and recording its workspace folder,
  created when the conversation's first prompt is submitted. A new one in an
  agent's folder, created just after an Enter was typed into that agent, is
  that agent's.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path

UUID_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.I)
OPENCODE_ID = re.compile(r"ses_[A-Za-z0-9_-]{8,64}\Z")
CONVERSATION_ID = UUID_ID
AFTER_ENTER = 30.0  # An agy conversation file appears within this many seconds of its first Enter.
MAX_HISTORY_TEXT = 20_000
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_CACHE_ENTRIES = 32
INTERNAL_USER_TAG = re.compile(
    r"^\s*<(?:command-name|command-message|command-args|local-command-stdout|local-command-caveat)\b",
    re.DOTALL,
)
AGY_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


@dataclass
class _HistoryCache:
    mtime_ns: int
    size: int
    offset: int
    items: list[dict] = field(default_factory=list)


_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_PATHS: dict[str, Path] = {}
_HISTORY_CACHE: dict[Path, _HistoryCache] = {}


def valid_uuid(conversation: object) -> bool:
    return isinstance(conversation, str) and bool(UUID_ID.match(conversation))


def valid_opencode(conversation: object) -> bool:
    return isinstance(conversation, str) and bool(OPENCODE_ID.match(conversation))


def valid(conversation: object, program: str | None = None) -> bool:
    if program == "opencode":
        return valid_opencode(conversation)
    if program in ("claude", "agy"):
        return valid_uuid(conversation)
    return valid_uuid(conversation) or valid_opencode(conversation)


def normalize(conversation: str) -> str:
    return conversation.lower() if valid_uuid(conversation) else conversation


def new_opencode_id() -> str:
    return "ses_" + uuid.uuid4().hex[:24]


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


def _tool_summary(name: str, tool_input: object) -> str:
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


def _clip(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_HISTORY_TEXT:
        return text, False
    return text[:MAX_HISTORY_TEXT] + "\n…(truncated)", True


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
        items.append({"role": "system", "text": "— 会話が要約されました —", "tools": [], "ts": ts, "truncated": False})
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
        clipped, truncated = _clip(text)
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
                    tools.append({"name": tname, "summary": _tool_summary(tname, block.get("input"))})
        text = "\n\n".join(texts)
        if not text and not tools:
            return
        if not text and tools and items and items[-1]["role"] == "assistant":
            items[-1]["tools"].extend(tools)
            if ts:
                items[-1]["ts"] = ts
        else:
            clipped, truncated = _clip(text) if text else ("", False)
            items.append({"role": "assistant", "text": clipped, "tools": tools, "ts": ts, "truncated": truncated})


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
        clipped, truncated = _clip(text)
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
                tools.append({"name": tname, "summary": _tool_summary(tname, call.get("args"))})
        if not text and not tools:
            return
        if not text and tools and items and items[-1]["role"] == "assistant":
            items[-1]["tools"].extend(tools)
            if ts:
                items[-1]["ts"] = ts
        else:
            clipped, truncated = _clip(text) if text else ("", False)
            items.append({"role": "assistant", "text": clipped, "tools": tools, "ts": ts,
                          "truncated": truncated or content_truncated})


def _read_jsonl_history(transcript: Path | None, append_fn, *, limit: int = 80) -> list[dict]:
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


def read_claude_history(session_id: str, *, limit: int = 80, path: Path | None = None) -> list[dict]:
    """Read recent user/assistant turns from a Claude Code JSONL transcript incrementally."""
    transcript = path if path is not None else claude_transcript(session_id)
    return _read_jsonl_history(transcript, _append_record, limit=limit)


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
    return _read_jsonl_history(transcript, _append_agy_record, limit=limit)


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
