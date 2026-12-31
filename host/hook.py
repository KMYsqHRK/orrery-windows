"""Claude Code and Codex hook: tell the host this agent started, took a prompt, or stopped.

Claude runs it for SessionStart, UserPromptSubmit and Stop (see
programs.build). It also passes on the session id, so the host can resume
this agent's own conversation even after /clear or /resume switched it.
Codex runs it as its ``notify`` program after each answer, with the event
as the last argument instead of on standard input.
It must never slow or change the agent: it prints nothing (Stop and
SessionStart output would reach the model), gives up after a moment, and
always exits 0.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request


def main() -> None:
    url, agent = os.environ.get("ORRERY_HOST_URL"), os.environ.get("ORRERY_AGENT")
    if not url or not agent:
        return
    try:
        if len(sys.argv) > 1:
            data = json.loads(sys.argv[-1])
            if data.get("type") != "agent-turn-complete":
                return
            event, session_id = "Stop", data.get("thread-id", "")
        else:
            data = json.loads(sys.stdin.read() or "{}")
            event, session_id = data.get("hook_event_name", ""), data.get("session_id", "")
    except (ValueError, AttributeError, OSError):
        return
    headers = {"Content-Type": "application/json", "X-Orrery": "1"}
    token = os.environ.get("ORRERY_HOST_TOKEN")
    if token:
        headers["X-Orrery-Token"] = token
    request = urllib.request.Request(
        url.rstrip("/") + "/api/hook", method="POST",
        data=json.dumps(dict(agent=agent, event=str(event)[:64],
                             session_id=str(session_id)[:64])).encode(),
        headers=headers)
    # The host is on 127.0.0.1: never route through a system proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(request, timeout=2).close()
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.exit(0)
