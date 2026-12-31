"""Registry of supported agent CLI adapters."""
from __future__ import annotations

from host.adapters.agy import AGY
from host.adapters.base import AgentAdapter, Launch, LaunchContext
from host.adapters.claude import CLAUDE
from host.adapters.codex import CODEX
from host.adapters.opencode import OPENCODE

_ADAPTERS: tuple[AgentAdapter, ...] = (CLAUDE, AGY, OPENCODE, CODEX)
_BY_ID: dict[str, AgentAdapter] = {adapter.id: adapter for adapter in _ADAPTERS}


def all_adapters() -> tuple[AgentAdapter, ...]:
    return _ADAPTERS


def adapter_ids() -> tuple[str, ...]:
    return tuple(adapter.id for adapter in _ADAPTERS)


def get_adapter(program: str) -> AgentAdapter:
    adapter = _BY_ID.get(program)
    if adapter is None:
        raise ValueError(f"unsupported program {program!r}")
    return adapter


def find_adapter(program: str | None) -> AgentAdapter | None:
    if not isinstance(program, str):
        return None
    return _BY_ID.get(program)


def all_cli_exes() -> frozenset[str]:
    exes: set[str] = set()
    for adapter in _ADAPTERS:
        exes.update(adapter.cli_exe_names)
    return frozenset(exes)


def program_for_client(client: str) -> str | None:
    for adapter in _ADAPTERS:
        if adapter.matches_client(client):
            return adapter.id
    return None


__all__ = [
    "AGY",
    "CLAUDE",
    "CODEX",
    "OPENCODE",
    "AgentAdapter",
    "Launch",
    "LaunchContext",
    "adapter_ids",
    "all_adapters",
    "all_cli_exes",
    "find_adapter",
    "get_adapter",
    "program_for_client",
]
