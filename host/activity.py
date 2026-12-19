"""Is an agent waiting at its prompt? Read from its rendered screen.

Typing a notice into a terminal is only safe at the agent's empty prompt:
in a dialog, Enter would pick an option (Claude's trust prompt defaults to
"No, exit"). So a dialog on screen always means "not idle", and each CLI's
own busy marker overrides whatever a hook last said.

Both CLIs draw their input box (a rule, the prompt mark, a rule) only while
they take input: a question for the person replaces it. So while the box is
on screen nothing above it is a dialog, whatever it says. That matters,
because the transcript above repeats the person's own prompts behind the
same mark ("> 1. fix the scroll" reads like the option "❯ 1. Yes") and the
agent's words ("Do you want to…"). Without the box, only the bottom of the
screen, where a dialog draws itself, is read for one.

Markers were read from Claude Code 2.1, Antigravity CLI 1.5 and OpenCode 2.6 screens.
"""
from __future__ import annotations

import re

from wcwidth import wcwidth  # pyte's own dependency, for its idea of a wide character.

# Selection lists and confirmations of either CLI.
DIALOG = re.compile(
    r"Enter to confirm|enter Confirm|↑/↓ Navigate|Do you want to|Do you trust"
    r"|trust this folder|\(y/n\)|^\s*[❯>]\s*\d+\.\s", re.IGNORECASE | re.MULTILINE)
CLAUDE_BUSY = re.compile(r"esc to interrupt", re.IGNORECASE)
# The input box of either CLI: a horizontal rule, then the prompt mark.
# Claude Code usually draws "❯", but a live agent under the host drew ">"
# (2.1.330, the same version that drew "❯" elsewhere); Antigravity draws ">".
RULE = re.compile(r"^\s*─{8,}\s*$")
PROMPT_MARKS = ("❯", ">")
BOX_ROWS = 12     # The input box sits within this many rows of the bottom.
BOX_HEIGHT = 10   # Rule to rule: a prompt of several lines makes the box taller.
DIALOG_ROWS = 20  # A dialog's question and options sit this close to the bottom.
AGY_IDLE_FOOTER = re.compile(r"^\s*\? for shortcuts")
AGY_BUSY = re.compile(r"esc to cancel", re.IGNORECASE)
# OpenCode's TUI draws a bottom rule (╹▀▀▀…) and a key-hint footer both on its
# centered welcome screen and at the bottom of a conversation. While working,
# the bottom status bar shows "esc interrupt" (or "esc again to interrupt").
# Its permission prompt has both a heading line ("Permission required") and an
# option line ("Allow once" / "Allow always") near the bottom; requiring both
# at line start keeps transcript mentions of those words from triggering dialog.
OPENCODE_DIALOG_TITLE = re.compile(r"^\s*[┃│]?\s*Permission required\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_DIALOG_ACTION = re.compile(r"^\s*[┃│]?\s*(?:Allow once|Allow always)\b", re.IGNORECASE | re.MULTILINE)
OPENCODE_BUSY = re.compile(r"esc (?:again to )?interrupt", re.IGNORECASE)
OPENCODE_RULE = re.compile(r"^\s*╹▀{8,}")
OPENCODE_FOOTER = re.compile(r"ctrl\+p\s+commands|shift\+tab\s+agents", re.IGNORECASE)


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


def dialog(text: str) -> bool:
    return bool(DIALOG.search(text))


def bottom(rows: list[str], count: int) -> list[str]:
    """The last ``count`` rows above any blank rows at the very bottom."""
    end = len(rows)
    while end and not rows[end - 1].strip():
        end -= 1
    return rows[max(0, end - count):end]


DIALOG_TOP_BORDER = re.compile(r"^\s*(?:─{8,}|[╭┌][─━]{4,})")
_OPTION_LINE = re.compile(r"^\s*(?:[❯>]\s|\d+\.\s)")
_QUESTION_LINE = re.compile(r"[?？]\s*$|Do you want|\(y/n\)", re.IGNORECASE)


def dialog_excerpt(rows: list[str], max_lines: int = DIALOG_ROWS) -> str:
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


def screen_state(program: str, rows: list[str]) -> str:
    """'idle', 'busy' or 'dialog' from the screen alone.

    For Claude, 'unclear' when the screen shows neither its busy marker nor
    its prompt box: then the hooks decide (Session.refresh), since a change
    in how Claude draws itself must not hide a finished turn.
    """
    if program == "opencode":
        if opencode_dialog(rows):
            return "dialog"
        if OPENCODE_BUSY.search("\n".join(bottom(rows, 8))):
            return "busy"
        if opencode_prompt(rows):
            return "idle"
        return "dialog" if dialog("\n".join(bottom(rows, DIALOG_ROWS))) else "busy"
    box = input_box(rows)
    if not box and dialog("\n".join(bottom(rows, DIALOG_ROWS))):
        return "dialog"
    if program == "agy":
        footer = next((row for row in reversed(rows) if row.strip()), "")
        if AGY_BUSY.search(footer):
            return "busy"
        return "idle" if AGY_IDLE_FOOTER.match(footer) else "busy"
    if CLAUDE_BUSY.search("\n".join(rows)):
        return "busy"
    return "idle" if box else "unclear"


def opencode_dialog(rows: list[str]) -> bool:
    """OpenCode permission prompt near the bottom: both heading and action lines."""
    tail = "\n".join(bottom(rows, 12))
    return bool(OPENCODE_DIALOG_TITLE.search(tail) and OPENCODE_DIALOG_ACTION.search(tail))


def opencode_prompt(rows: list[str]) -> bool:
    """OpenCode's prompt border or key-hint bar (centered on welcome, bottom in chat)."""
    return any(OPENCODE_RULE.match(row) or OPENCODE_FOOTER.search(row) for row in rows)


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
