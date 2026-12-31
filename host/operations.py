"""What paired PCs did to the agents of this one, for the person here to look up.

One JSON object per line, oldest first: 'python hub/cli.py peer log' shows it.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from host.programs import state_dir
from hub.db import now

MAX_FILE = 1 << 20   # Then it becomes the .old one, and the .old one before it goes.
MAX_TEXT = 4000


def log_path() -> Path:
    return state_dir() / "peer_operations.jsonl"


def record(path: Path, peer: str, operation: dict, question: str, result: str) -> None:
    """``result`` is "done", or why it was not. For an answer, ``question`` is what it was for."""
    row = dict(ts=now(), peer=peer, agent=operation["name"], kind=operation["kind"], result=result)
    for name, text in (("text", operation.get("text")), ("key", operation.get("key")), ("question", question)):
        if text:
            row[name] = text if len(text) <= MAX_TEXT else f"{text[:MAX_TEXT]}… ({len(text)} characters)"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > MAX_FILE:
                os.replace(path, path.with_suffix(".old.jsonl"))
        except OSError:  # Not there yet, or someone is reading it: then next time.
            pass
        with path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(row) + "\n")
    except OSError as exc:
        print(f"peer operations: not recorded: {exc}", file=sys.stderr, flush=True)


def recent(path: Path, count: int) -> list[dict]:
    """The last ``count`` operations, oldest first."""
    rows = []
    for file in (path.with_suffix(".old.jsonl"), path):
        try:
            lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:  # Cut off when the PC went down.
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows[-count:] if count > 0 else []
