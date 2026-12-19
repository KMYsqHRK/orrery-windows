"""How to start each supported agent CLI on Windows.

Each launch joins the hub as ``name``: the hub's MCP server gets the name
both as ``--agent`` (Claude, per-launch MCP config) and as ``ORRERY_AGENT``
(Antigravity, whose MCP servers are registered globally and inherit the
CLI's environment). Per-agent files live under the host's state directory.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from host import conversations

WINDOWS = Path(__file__).resolve().parent.parent
MCP_SERVER = WINDOWS / "hub" / "mcp_server.py"
HOOK = Path(__file__).resolve().parent / "hook.py"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
MCP_NAME = "orrery-hub"
PROGRAMS = ("claude", "agy", "opencode")
EXE_ENV = {"claude": "ORRERY_CLAUDE", "agy": "ORRERY_AGY", "opencode": "ORRERY_OPENCODE"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def state_dir() -> Path:
    configured = os.environ.get("ORRERY_WIN_STATE")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    return Path(base) / "orrery-win"


def agent_pid_path(name: str) -> Path:
    return state_dir() / "agents" / name / "pid"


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


def find_executable(program: str) -> str | None:
    override = os.environ.get(EXE_ENV[program])
    if override:
        return override if Path(override).is_file() else None
    found = shutil.which(program)
    if found:
        return resolve_launcher(found)
    if program == "agy":
        default = Path.home() / ".gemini" / "bin" / "agy.exe"
        if default.is_file():
            return str(default)
    return None


# Markers a running Claude Code session sets for its own children. A host
# started from inside Claude Code (e.g. the VS Code panel) must not pass
# them on: the agent would think it is a child session (no transcript, the
# parent's session id and messaging socket). User configuration such as
# CLAUDE_CODE_GIT_BASH_PATH is kept.
SESSION_MARKERS = re.compile(
    r"CLAUDECODE|CLAUDE_PID|CLAUDE_EFFORT|CLAUDE_AGENT_SDK_VERSION|MCP_CONNECTION_NONBLOCKING"
    r"|CLAUDE_CODE_(?:\w*(?:CHILD|SESSION|MESSAGING|ENTRYPOINT|EXECPATH|SDK|STARTUP)\w*"
    r"|QUESTION_PREVIEW_FORMAT|ENABLE_TASKS)", re.IGNORECASE)


def clean_environment(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if not SESSION_MARKERS.fullmatch(k)}


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    conversation: str | None = None  # The conversation this run opens, when known up front.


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


def build(program: str, name: str, *, resume: bool = False, conversation: str | None = None,
          model: str | None = None, hub_db: str | None = None, host_url: str | None = None,
          host_token: str | None = None,
          extra_args: list[str] | None = None) -> Launch:
    """The command line for one agent.

    ``resume`` reopens ``conversation``, the agent's own. Never ``--continue``:
    it takes the folder's newest conversation, which may belong to someone
    else (see conversations.py). Without a conversation to reopen, a new one
    starts.
    """
    if program not in PROGRAMS:
        raise ValueError(f"unsupported program {program!r}")
    exe = find_executable(program)
    if exe is None:
        raise FileNotFoundError(f"{program} was not found (set {EXE_ENV[program]} to its path)")
    folder = state_dir() / "agents" / name
    folder.mkdir(parents=True, exist_ok=True)
    env = clean_environment(dict(os.environ))
    env["ORRERY_AGENT"] = name
    env["ORRERY_WIN_STATE"] = str(state_dir())
    if program == "agy":
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if hub_db:
        env["ORRERY_HUB_DB"] = hub_db
    if host_url:
        env["ORRERY_HOST_URL"] = host_url
    if host_token:
        env["ORRERY_HOST_TOKEN"] = host_token
    server_args = [str(MCP_SERVER), "--agent", name] + (["--db", hub_db] if hub_db else [])
    if program == "claude":
        mcp = folder / "mcp.json"
        mcp.write_text(json.dumps({"mcpServers": {MCP_NAME: {
            "type": "stdio", "command": sys.executable, "args": server_args}}}), encoding="utf-8")
        argv = [exe, "--mcp-config", str(mcp), "--allowedTools", f"mcp__{MCP_NAME}"]
        if host_url:
            # Hooks report idle/busy to the host. Forward slashes and quotes
            # work in both Git Bash and cmd, which Claude may use for hooks.
            command = f'"{Path(sys.executable).as_posix()}" "{HOOK.as_posix()}"'
            hooks = {event: [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]
                     for event in HOOK_EVENTS}
            settings = folder / "claude-settings.json"
            settings.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
            argv += ["--settings", str(settings)]
        if resume and conversations.claude_saved(conversation or ""):
            argv += ["--resume", conversation]
        else:
            # Claude saves nothing until the first prompt, so an id that was
            # never used is simply given again.
            if not (resume and conversations.valid_uuid(conversation)):
                conversation = str(uuid.uuid4())
            argv += ["--session-id", conversation]
    elif program == "opencode":
        # --standalone gives each agent a private server so per-agent MCP
        # identity (ORRERY_AGENT / --agent) and model overrides never collide.
        if not (resume and conversations.valid_opencode(conversation)):
            conversation = conversations.new_opencode_id()
        argv = [exe, "--standalone", "--session", conversation]
        env["OPENCODE_CONFIG_CONTENT"] = _opencode_config_content(
            env.get("OPENCODE_CONFIG_CONTENT"), server_args, model or None)
    else:
        settings = folder / "agy-settings.json"
        settings.write_text(json.dumps({"permissions": {"allow": [f"mcp({MCP_NAME}/*)"]}}),
                            encoding="utf-8")
        argv = [exe, "--settings", str(settings)]
        if resume and conversations.valid_uuid(conversation):
            argv += ["--conversation", conversation]
        else:
            conversation = None  # Found once its file appears (Manager.track_agy).
    return Launch(argv=argv + list(extra_args or []), env=env, conversation=conversation)


def hub_registration(listing: str, server: Path = MCP_SERVER) -> bool | str:
    """Read ``agy mcp list``: True if the hub is registered with this copy's
    mcp_server.py, "other" if it runs another one (say a copy that was moved
    or deleted), False if it is not registered."""
    for line in listing.splitlines():
        if line.split()[:1] == [MCP_NAME]:
            return True if os.path.normcase(str(server)) in os.path.normcase(line) else "other"
    return False


def agy_hub_registered() -> bool | str | None:
    """hub_registration of the installed agy; None when agy is missing or fails."""
    exe = find_executable("agy")
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, "mcp", "list"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=20,
                             creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return hub_registration(out)


def register_agy_hub() -> str:
    exe = find_executable("agy")
    if exe is None:
        raise FileNotFoundError("agy was not found")
    done = subprocess.run([exe, "mcp", "add", MCP_NAME, sys.executable, str(MCP_SERVER)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=30, creationflags=NO_WINDOW)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout).strip()[:500])
    return done.stdout.strip()
