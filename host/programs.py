"""How to start each supported agent CLI on Windows.

CLI-specific launch, executable lookup, model discovery and registration live
in ``host/adapters/``. This module provides shared environment/state helpers
and delegates per-CLI operations to the adapter registry.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from host import adapters
from host.adapters.agy import AGY, hub_registration
from host.adapters.base import (
    Launch,
    LaunchContext,
    MCP_NAME,
    MCP_SERVER,
    NO_WINDOW,
    WINDOWS,
    resolve_launcher,
)
from host.adapters.claude import HOOK, HOOK_EVENTS
from host.adapters.opencode import OPENCODE, opencode_models

PROGRAMS = adapters.adapter_ids()
EXE_ENV = {adapter.id: adapter.exe_env for adapter in adapters.all_adapters()}


def state_dir() -> Path:
    configured = os.environ.get("ORRERY_WIN_STATE")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    return Path(base) / "orrery-win"


def agent_pid_path(name: str) -> Path:
    return state_dir() / "agents" / name / "pid"


def find_executable(program: str) -> str | None:
    return adapters.get_adapter(program).find_executable()


# Markers a running agent session sets for its own children. A host started
# from inside Claude Code (e.g. the VS Code panel) or Antigravity must not
# pass them on: the agent would think it is a child session (no transcript,
# the parent's session id and messaging socket). User configuration such as
# CLAUDE_CODE_GIT_BASH_PATH is kept.
SESSION_MARKERS = re.compile(
    r"CLAUDECODE|CLAUDE_PID|CLAUDE_EFFORT|CLAUDE_AGENT_SDK_VERSION|MCP_CONNECTION_NONBLOCKING"
    r"|AGY_CLI_DISABLE_AUTO_UPDATE"
    r"|CLAUDE_CODE_(?:\w*(?:CHILD|SESSION|MESSAGING|ENTRYPOINT|EXECPATH|SDK|STARTUP)\w*"
    r"|QUESTION_PREVIEW_FORMAT|ENABLE_TASKS)", re.IGNORECASE)


def clean_environment(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if not SESSION_MARKERS.fullmatch(k)}


def build(program: str, name: str, *, resume: bool = False, conversation: str | None = None,
          model: str | None = None, effort: str | None = None, hub_db: str | None = None, host_url: str | None = None,
          host_token: str | None = None,
          extra_args: list[str] | None = None) -> Launch:
    """The command line for one agent.

    ``resume`` reopens ``conversation``, the agent's own. Never ``--continue``:
    it takes the folder's newest conversation, which may belong to someone
    else (see conversations.py). Without a conversation to reopen, a new one
    starts.
    """
    adapter = adapters.get_adapter(program)
    exe = adapter.find_executable()
    if exe is None:
        raise FileNotFoundError(f"{program} was not found (set {adapter.exe_env} to its path)")
    folder = state_dir() / "agents" / name
    folder.mkdir(parents=True, exist_ok=True)
    env = clean_environment(dict(os.environ))
    env["ORRERY_AGENT"] = name
    env["ORRERY_WIN_STATE"] = str(state_dir())
    if hub_db:
        env["ORRERY_HUB_DB"] = hub_db
    if host_url:
        env["ORRERY_HOST_URL"] = host_url
    if host_token:
        env["ORRERY_HOST_TOKEN"] = host_token
    server_args = [str(MCP_SERVER), "--agent", name] + (["--db", hub_db] if hub_db else [])
    ctx = LaunchContext(
        name=name,
        folder=folder,
        env=env,
        server_args=server_args,
        resume=resume,
        conversation=conversation,
        model=model,
        effort=effort,
        hub_db=hub_db,
        host_url=host_url,
        host_token=host_token,
        extra_args=extra_args,
    )
    return adapter.build_launch(exe, ctx)


def agy_hub_registered() -> bool | str | None:
    """hub_registration of the installed agy; None when agy is missing or fails."""
    return AGY.hub_registered(runner=subprocess.run)


def register_agy_hub() -> str:
    return AGY.register_hub(runner=subprocess.run)


__all__ = [
    "EXE_ENV",
    "HOOK",
    "HOOK_EVENTS",
    "Launch",
    "MCP_NAME",
    "MCP_SERVER",
    "NO_WINDOW",
    "OPENCODE",
    "PROGRAMS",
    "SESSION_MARKERS",
    "WINDOWS",
    "agent_pid_path",
    "agy_hub_registered",
    "build",
    "clean_environment",
    "find_executable",
    "hub_registration",
    "opencode_models",
    "register_agy_hub",
    "resolve_launcher",
    "state_dir",
]
