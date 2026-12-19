"""Which conversation each agent is in, so RESUME reopens that one and no other.

Per-CLI conversation id validation, transcript discovery, history parsing and
background tracking live in ``host/adapters/``. This module re-exports the
shared helpers and dispatches generic operations to the adapter registry.
"""
from __future__ import annotations

from host import adapters
from host.adapters.agy import (
    AFTER_ENTER,
    AGY_USER_REQUEST,
    agy_brain,
    agy_conversations,
    agy_transcript,
    agy_workspace_is,
    created,
    folder_forms,
    new_agy_conversations,
    read_agy_history,
)
from host.adapters.base import (
    MAX_CACHE_ENTRIES,
    MAX_HISTORY_TEXT,
    MAX_TAIL_BYTES,
    UUID_ID,
    valid_uuid,
)
from host.adapters.claude import (
    INTERNAL_USER_TAG,
    claude_projects,
    claude_saved,
    claude_transcript,
    read_claude_history,
)
from host.adapters.opencode import (
    OPENCODE_ID,
    new_opencode_id,
    valid_opencode,
)

CONVERSATION_ID = UUID_ID


def valid(conversation: object, program: str | None = None) -> bool:
    if program is not None:
        adapter = adapters.find_adapter(program)
        if adapter is not None:
            return adapter.valid_conversation(conversation)
    return any(adapter.valid_conversation(conversation) for adapter in adapters.all_adapters())


def normalize(conversation: str, program: str | None = None) -> str:
    if program is not None:
        adapter = adapters.find_adapter(program)
        if adapter is not None:
            return adapter.normalize_conversation(conversation)
    return conversation.lower() if valid_uuid(conversation) else conversation


__all__ = [
    "AFTER_ENTER",
    "AGY_USER_REQUEST",
    "CONVERSATION_ID",
    "INTERNAL_USER_TAG",
    "MAX_CACHE_ENTRIES",
    "MAX_HISTORY_TEXT",
    "MAX_TAIL_BYTES",
    "OPENCODE_ID",
    "UUID_ID",
    "agy_brain",
    "agy_conversations",
    "agy_transcript",
    "agy_workspace_is",
    "claude_projects",
    "claude_saved",
    "claude_transcript",
    "created",
    "folder_forms",
    "new_agy_conversations",
    "new_opencode_id",
    "normalize",
    "read_agy_history",
    "read_claude_history",
    "valid",
    "valid_opencode",
    "valid_uuid",
]
