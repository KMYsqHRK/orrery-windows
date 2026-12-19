"""Is an agent waiting at its prompt? Read from its rendered screen.

Typing a notice into a terminal is only safe at the agent's empty prompt:
in a dialog, Enter would pick an option (Claude's trust prompt defaults to
"No, exit"). Per-CLI screen classification lives in ``host/adapters/``; this
module renders pyte screens and dispatches to the corresponding adapter.
"""
from __future__ import annotations

from wcwidth import wcwidth  # pyte's own dependency, for its idea of a wide character.

from host import adapters
from host.adapters.agy import AGY_BUSY, AGY_IDLE_FOOTER
from host.adapters.base import (
    BOX_HEIGHT,
    BOX_ROWS,
    DIALOG,
    DIALOG_ROWS,
    DIALOG_TOP_BORDER,
    PROMPT_MARKS,
    RULE,
    bottom,
    default_dialog_excerpt,
    dialog,
    input_box,
)
from host.adapters.claude import CLAUDE_BUSY
from host.adapters.opencode import (
    OPENCODE_BUSY,
    OPENCODE_DIALOG_ACTION,
    OPENCODE_DIALOG_TITLE,
    OPENCODE_FOOTER,
    OPENCODE_RULE,
    opencode_dialog,
    opencode_prompt,
)


def lines(screen) -> list[str]:
    """The screen's rows as text, like pyte's ``screen.display``.

    ``display`` raises IndexError on the right half of a wide character
    whose left half was overwritten (ConPTY repaints Japanese text from the
    middle), and one such cell would stop every activity check; here it
    reads as the blank a terminal shows.
    """
    rows = []
    for y in range(screen.lines):
        line, cells, right_half = screen.buffer[y], [], False
        for x in range(screen.columns):
            char = line[x].data
            if right_half:
                right_half = False
                if not char:  # The wide character's own right half.
                    continue
            cells.append(char or " ")
            right_half = bool(char) and wcwidth(char[0]) == 2
        rows.append("".join(cells).rstrip())
    return rows


def dialog_excerpt(rows: list[str], max_lines: int = DIALOG_ROWS,
                   program: str | None = None) -> str:
    """Plain-text excerpt of the confirmation dialog near the bottom of the screen."""
    adapter = adapters.find_adapter(program)
    if adapter is not None:
        return adapter.dialog_excerpt(rows, max_lines=max_lines)
    return default_dialog_excerpt(rows, max_lines=max_lines)


def screen_state(program: str, rows: list[str]) -> str:
    """'idle', 'busy' or 'dialog' from the screen alone.

    For Claude, 'unclear' when the screen shows neither its busy marker nor
    its prompt box: then the hooks decide (Session.refresh), since a change
    in how Claude draws itself must not hide a finished turn.
    """
    adapter = adapters.find_adapter(program)
    if adapter is not None:
        return adapter.screen_state(rows)
    return adapters.CLAUDE.screen_state(rows)


__all__ = [
    "AGY_BUSY",
    "AGY_IDLE_FOOTER",
    "BOX_HEIGHT",
    "BOX_ROWS",
    "CLAUDE_BUSY",
    "DIALOG",
    "DIALOG_ROWS",
    "DIALOG_TOP_BORDER",
    "OPENCODE_BUSY",
    "OPENCODE_DIALOG_ACTION",
    "OPENCODE_DIALOG_TITLE",
    "OPENCODE_FOOTER",
    "OPENCODE_RULE",
    "PROMPT_MARKS",
    "RULE",
    "bottom",
    "dialog",
    "dialog_excerpt",
    "input_box",
    "lines",
    "opencode_dialog",
    "opencode_prompt",
    "screen_state",
]
