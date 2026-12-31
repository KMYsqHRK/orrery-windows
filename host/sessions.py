"""Agent terminals owned by the host: one ConPTY per running agent.

The host, not a browser tab, owns each terminal, so closing or reloading
the page leaves the agents running. A late viewer gets the recent output
replayed, then live output. The roster (name, program, folder) is kept in
agents.json; terminals themselves end with the host.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

import pyte

from hub.db import Hub, HubError, check_name
from host import activity, adapters, conversations, programs
from host.adapters.agy import AMBIGUOUS_ENTER, LATE_REPLIES
from host.adapters.base import MAX_MODEL_LEN
from host.adapters.claude import HOOK_GRACE, STUCK_BUSY

REPLAY_CHARS = 400_000
REDRAW = 0.15      # Longer than a CLI takes to draw its screen anew.
PASTE_SHOWN = 3.0  # The longest wait for pasted text to appear (adapter.prompt_holds).
ENTER_TAKEN = 1.5  # How long the prompt may still show it after Enter.
ENTER_AGAIN = 2
ENTER_DELAY = 0.5  # Between a submitted prompt and its Enter, as two separate writes.
# Escape sequences a viewer sends without anyone typing: the browser
# terminal answers the TUI's queries (device attributes, cursor position)
# and reports focus and the mouse. Arrow keys are CSI too. None of them can
# leave a half-written prompt, so only what remains counts as typing.
# ESC before a plain key is Alt+key, which a person presses: Alt+V is how
# Claude Code on Windows pastes an image, and it attaches one to the prompt.
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
                     r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?|\x1bO.|\x1b\\", re.DOTALL)


def typed(data: str) -> bool:
    return bool(ESCAPES.sub("", data))


# Keys that move a selection. No answer a terminal gives by itself ends like these.
MOVES = re.compile(r"\x1b(?:\[[\d;]*|O)[ABCDFH]|\x1b\[[\d;]+~")


# Queries a TUI sends its terminal (cursor position, device attributes,
# colours, window size). Antigravity asks for the cursor position before
# every redraw. A late viewer replaying old output must not answer old
# queries: the stale answers would reach the live program as input and it
# would draw at the wrong place.
QUERIES = re.compile(r"\x1b\[[?>=]?\d*[nc]|\x1b\[\??u|\x1b\[\??\d*\$p|\x1b\[1[48]t"
                     r"|\x1b\][0-9]+;\?(?:\x07|\x1b\\)", re.DOTALL)
# ConPTY / Claude Code TUI redraws frequently emit ESC[3J (Erase Scrollback),
# wiping xterm.js's scrollback buffer so the user cannot scroll up.
CLEAR_SCROLLBACK = re.compile(r"\x1b\[3J")


def clean_choice(program: str, model: object, effort: object) -> tuple[str | None, str | None]:
    adapter = adapters.find_adapter(program)
    if adapter is None:
        return None, None
    try:
        return adapter.clean_choice(model, effort)
    except ValueError as exc:
        raise HubError(str(exc)) from exc


def without_queries(data: str) -> str:
    return QUERIES.sub("", data)


def for_viewer(data: str) -> str:
    return CLEAR_SCROLLBACK.sub("", data)


def check_extra_args(raw: object) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise HubError("extra_args must be a list of non-empty strings")
    return list(raw) if raw else None


def _write_agent_pid(name: str, pid: int | None) -> None:
    if not isinstance(pid, int) or pid <= 0:
        return
    path = programs.agent_pid_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(f"{pid}\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _clear_agent_pid(name: str, expected_pid: int | None = None) -> None:
    path = programs.agent_pid_path(name)
    try:
        if expected_pid is not None:
            current = path.read_text(encoding="utf-8").strip()
            if current != str(expected_pid):
                return
        path.unlink(missing_ok=True)
    except OSError:
        pass


@dataclass
class Agent:
    name: str
    program: str
    cwd: str
    conversation: str | None = None  # Its own conversation, which RESUME reopens.
    extra_args: list[str] | None = None  # Per-agent CLI arguments (e.g. --model).
    model: str | None = None             # As the CLI names it; None: its default.
    effort: str | None = None            # How hard it thinks; None: the CLI's default.


class Session:
    """One ConPTY child, its rendered screen and the viewers attached to it.

    ``activity`` is what the dispatcher needs: 'starting', 'busy' or 'idle'
    (waiting at its prompt since ``idle_since``). Claude reports it through
    hooks; Antigravity has none, so its screen decides. Either way a dialog
    or a busy marker on screen wins. A Claude screen that shows neither its
    busy marker nor its prompt box does not overrule a Stop hook.
    """

    def __init__(self, name: str, loop: asyncio.AbstractEventLoop, program: str = "claude"):
        self.name, self.loop, self.program = name, loop, program
        self.adapter = adapters.find_adapter(program) or adapters.CLAUDE
        self.proc = None
        self.screen = pyte.Screen(120, 30)
        self.stream = pyte.Stream(self.screen)
        self.hook_state: str | None = None  # Last state a Claude hook reported.
        self.activity = "starting"
        self.idle_since: float | None = None
        self.hold_until = 0.0  # After an injected notice: busy until the CLI redraws.
        self.injecting = False
        self.inject_lock = asyncio.Lock()
        # The viewer that last typed or resized. Only it may send the
        # terminal's automatic answers, so two open tabs never answer twice.
        self.owner = None
        self.chunks: list[str] = []
        self.chars = 0
        self.viewers: set[asyncio.Queue] = set()
        self.status = "stopped"
        self.exit_code: int | None = None
        self.started_ts: float | None = None
        self.last_output = 0.0
        self.last_input = 0.0
        self.last_submit = 0.0
        self.enters: deque[float] = deque(maxlen=20)  # When Enter was typed, by anyone.
        self.keys = 0  # How often a key was pressed, by anyone.
        self.rows, self.cols = 30, 120

    def start(self, launch: programs.Launch, cwd: str, rows: int, cols: int) -> None:
        from winpty import PtyProcess  # Windows only; imported when a terminal starts.

        self.rows, self.cols = rows, cols
        self.proc = PtyProcess.spawn(launch.argv, cwd=cwd, env=launch.env, dimensions=(rows, cols))
        _write_agent_pid(self.name, getattr(self.proc, "pid", None))
        self.status, self.exit_code, self.started_ts = "running", None, time.time()
        self.chunks, self.chars = [], 0
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.Stream(self.screen)
        self.hook_state, self.activity, self.idle_since, self.hold_until = None, "starting", None, 0.0
        self.broadcast(("reset", None))
        threading.Thread(target=self._read, args=(self.proc,), daemon=True,
                         name=f"pty-{self.name}").start()

    def _read(self, proc) -> None:
        while True:
            try:
                data = proc.read(65536)
            except (EOFError, OSError):
                break
            if data:
                self.loop.call_soon_threadsafe(self._output, proc, data)
        self.loop.call_soon_threadsafe(self._exited, proc)

    def _output(self, proc, data: str) -> None:
        if proc is not self.proc:
            return
        self.last_output = time.time()
        try:
            self.stream.feed(data)
        except Exception:  # A sequence pyte cannot parse must not stop the terminal.
            pass
        clean = for_viewer(data)
        self.chunks.append(clean)
        self.chars += len(clean)
        while self.chars > REPLAY_CHARS and len(self.chunks) > 1:
            self.chars -= len(self.chunks.pop(0))
        self.broadcast(("output", clean))

    def _exited(self, proc) -> None:
        if proc is not self.proc:
            return
        _clear_agent_pid(self.name, getattr(proc, "pid", None))
        try:
            proc.isalive()
            self.exit_code = proc.exitstatus
        except Exception:
            self.exit_code = None
        self.status, self.activity, self.idle_since = "exited", "stopped", None
        self.broadcast(("exit", self.exit_code))

    def broadcast(self, event) -> None:
        for queue in list(self.viewers):
            queue.put_nowait(event)

    def replay(self) -> str:
        return without_queries("".join(self.chunks))

    def write(self, data: str, *, user: bool = True) -> None:
        """``user=False`` for the host's own notices: they are not someone typing."""
        if self.status == "running" and self.proc is not None:
            if user and typed(data):
                self.last_input = time.time()
            if "\r" in data:
                self.enters.append(time.time())
            if typed(data) or MOVES.search(data):
                self.keys += 1
            try:
                self.proc.write(data)
            except (EOFError, OSError):
                pass

    def viewer_input(self, viewer, data: str) -> None:
        """Input from a browser view: typing from anyone, answers from the owner only."""
        data = self.adapter.filter_viewer_input(data)
        if not data:
            return
        if typed(data):
            self.owner = viewer
        elif viewer is not self.owner:
            return
        self.write(data)

    def viewer_resize(self, viewer, rows: int, cols: int) -> None:
        self.owner = viewer
        self.resize(rows, cols)

    @property
    def bracketed_paste(self) -> bool:
        """The program turned on bracketed paste (ESC[?2004h); pyte keeps private modes << 5."""
        return (2004 << 5) in self.screen.mode

    def pasted(self, text: str) -> str:
        """Text to write so it lands at the prompt as one piece, without submitting.

        Claude Code takes a fast burst of plain input for a paste and folds an
        Enter that follows soon after into it as a newline, so whenever the
        program understands bracketed paste the text is marked as one.
        Several lines are always bracketed, so their newlines do not submit early.
        """
        if self.bracketed_paste or "\n" in text:
            return "\x1b[200~" + text.replace("\n", "\r") + "\x1b[201~"
        return text

    def holds(self, text: str) -> bool | None:
        return self.adapter.prompt_holds(self.screen_rows(), text)

    async def paste(self, text: str) -> bool:
        """Write ``text`` to the prompt; done once it is there, where the CLI needs that.

        False: a question is on the screen of such a CLI, so nothing was written.
        """
        looks = self.holds(text) is not None
        if looks and await self.comes_to_ask():
            return False
        self.write(self.pasted(text), user=False)
        until = time.monotonic() + PASTE_SHOWN
        while (looks and self.status == "running" and not self.holds(text) and not self.asking()
               and time.monotonic() < until):
            await asyncio.sleep(0.05)
        return True

    async def enter(self, text: str) -> bool:
        """Enter for the ``text`` just pasted, again if the CLI left it at the prompt.

        False: a question came up meanwhile and Enter would have answered it.
        """
        looks = self.holds(text) is not None
        if looks and await self.comes_to_ask():
            return False
        self.write("\r", user=False)
        for _ in range(ENTER_AGAIN if looks else 0):
            until = time.monotonic() + ENTER_TAKEN
            while self.status == "running" and self.holds(text) and time.monotonic() < until:
                await asyncio.sleep(0.05)
            # A prompt that holds the text is no question; look once more, right before the key.
            if await self.comes_to_ask() or self.status != "running" or not self.holds(text):
                break
            self.write("\r", user=False)
        return True

    def asking(self) -> bool:
        """A question is on the screen at this moment (``activity`` may be a second old)."""
        return activity.screen_state(self.program, self.screen_rows()) == "dialog"

    async def comes_to_ask(self) -> bool:
        """``asking``, but not deceived by a screen that is just being redrawn."""
        if not self.asking():
            await asyncio.sleep(REDRAW)
        return self.asking()

    def question(self) -> tuple[str, str]:
        """The question on the screen and a mark that tells it from any other, or two empty texts.

        The next question may read just the same, so the mark also changes with every key typed.
        """
        if self.status != "running" or not self.asking():
            return "", ""
        rows = self.screen_rows()
        text = activity.dialog_excerpt(rows, program=self.program) or "\n".join(rows).strip()
        return text, hashlib.sha256(f"{self.started_ts} {self.keys} {text}".encode("utf-8", "replace")).hexdigest()

    async def submit(self, viewer, text: str, *, careful: bool = False) -> str | None:
        """A finished prompt from the composer: the text, then Enter.

        The person wrote it outside the terminal, so nothing half-written
        is left at the agent's prompt and notices may follow as usual.

        ``careful`` is for someone who does not see this terminal live: no
        Enter then while a question is on the screen, since it would answer
        that. Returns why the prompt did not go in, or None.
        """
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if not text or self.status != "running":
            return "not_running"
        async with self.inject_lock:
            if self.status != "running":
                return "not_running"
            if careful and await self.comes_to_ask():
                return "needs_answer"
            if self.status != "running":
                return "not_running"
            self.owner = viewer
            self.injecting = True
            try:
                self.last_submit = time.time()
                if not await self.paste(text):
                    return "needs_answer"
                await asyncio.sleep(ENTER_DELAY)
                if careful and await self.comes_to_ask():  # It came up in between.
                    self.last_input = time.time()  # Half-written: no notice on top of it.
                    return "not_entered"
                if careful and self.status != "running":
                    return "not_running"
                if not await self.enter(text):
                    self.last_input = time.time()
                    return "not_entered"
                return None
            finally:
                self.injecting = False

    async def answer(self, key: str, seen: str) -> tuple[str | None, str]:
        """One key for the question that was ``seen`` (its mark).

        Returns why it was not typed, or None, and the question on the screen at that moment.
        """
        async with self.inject_lock:
            if self.status != "running":
                return "not_running", ""
            text, mark = self.question()
            if mark != seen:
                return "changed" if mark else "no_question", text
            self.write(key)
            self.keys += 1  # Esc alone is no typing to write().
            return None, text

    async def interrupt(self, viewer) -> None:
        """Send the adapter's interrupt sequence(s) to stop the current turn."""
        if self.status != "running":
            return
        self.owner = viewer
        seen = activity.screen_state(self.program, self.screen_rows())
        for seq, delay in self.adapter.interrupt_sequences(seen):
            if delay > 0:
                await asyncio.sleep(delay)
                if self.status != "running":
                    return
            self.write(seq, user=False)

    def resize(self, rows: int, cols: int) -> None:
        rows, cols = max(5, min(int(rows), 500)), max(20, min(int(cols), 1000))
        if (rows, cols) != (self.rows, self.cols) and self.status == "running":
            self.rows, self.cols = rows, cols
            self.proc.setwinsize(rows, cols)
            self.screen.resize(rows, cols)

    # Activity -----------------------------------------------------------

    def screen_rows(self) -> list[str]:
        return activity.lines(self.screen)

    def hook(self, event: str) -> None:
        """A Claude hook: SessionStart/Stop mean idle, UserPromptSubmit busy."""
        if event in ("SessionStart", "Stop"):
            self.hook_state = "idle"
        elif event == "UserPromptSubmit":
            self.hook_state = "busy"
        self.refresh()

    def refresh(self, now: float | None = None) -> str:
        if self.status != "running":
            return self.activity
        now = time.time() if now is None else now
        seen = activity.screen_state(self.program, self.screen_rows())
        state = self.adapter.resolve_activity(
            seen=seen,
            now=now,
            hold_until=self.hold_until,
            last_output=self.last_output,
            started_ts=self.started_ts,
            hook_state=self.hook_state,
        )
        if state == "idle" and self.activity != "idle":
            self.idle_since = now
        elif state != "idle":
            self.idle_since = None
        self.activity = state
        return state

    def notified(self, now: float | None = None) -> None:
        """A notice was just typed: busy until the CLI has had time to take it."""
        now = time.time() if now is None else now
        self.hold_until = now + 3.0
        self.hook_state = "busy" if self.hook_state else None
        self.activity, self.idle_since = "busy", None

    def stop(self) -> None:
        proc = self.proc
        if proc is not None and self.status == "running":
            try:
                proc.terminate(force=True)
            except Exception:
                pass


class Manager:
    def __init__(self, loop: asyncio.AbstractEventLoop, *, hub_db: str | None = None,
                 host_url: str | None = None, host_token: str | None = None, builder=None):
        self.queued: dict[str, int] = {}  # Pending notices per agent, set by the dispatcher.
        self.waiting: dict[str, str] = {}  # Why those notices wait.
        # Per agent: whose it is, its conversation, (model, effort), and whether that was read
        # after it stopped. A scan runs beside remove() and create(), so it may still
        # write for an agent that is gone: the Agent itself tells it from a namesake.
        self.models_used: dict[str, tuple[Agent, str | None, tuple[str | None, str | None], bool]] = {}
        self.paused: set[str] = set()  # Agents whose wake budget ran out.
        self.loop, self.hub_db, self.host_url = loop, hub_db, host_url
        self.host_token = host_token
        self.builder = builder or programs.build  # Tests launch a stand-in program.
        self.hub = Hub(hub_db)
        self.path = programs.state_dir() / "agents.json"
        self.agents: dict[str, Agent] = {}
        self.sessions: dict[str, Session] = {}
        self.load()

    # Roster -------------------------------------------------------------

    def load(self) -> None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = []
        for row in rows if isinstance(rows, list) else []:
            try:
                agent = Agent(check_name(row["name"]), row["program"], row["cwd"])
            except (KeyError, TypeError, HubError):
                continue
            if conversations.valid(row.get("conversation"), agent.program):
                agent.conversation = conversations.normalize(row["conversation"])
            try:
                agent.extra_args = check_extra_args(row.get("extra_args"))
            except HubError:
                agent.extra_args = None
            try:
                agent.model, agent.effort = clean_choice(agent.program, row.get("model"), row.get("effort"))
            except HubError:
                try:  # An effort that is gone must not take the model with it.
                    agent.model, agent.effort = clean_choice(agent.program, row.get("model"), None)
                except HubError:
                    agent.model = agent.effort = None
            if agent.program in programs.PROGRAMS:
                self.agents[agent.name.lower()] = agent

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(a) for a in self.agents.values()], indent=2,
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, name: str) -> Agent:
        agent = self.agents.get(str(name).lower())
        if agent is None:
            raise KeyError(name)
        return agent

    def create(self, name: str, program: str, cwd: str, *, start: bool = False,
               resume: bool = False, rows: int = 30, cols: int = 120,
               extra_args: list[str] | None = None, model: str | None = None,
               effort: str | None = None) -> Agent:
        """Add an agent to the roster; with ``start``, only once its terminal is up.

        A start that fails (the CLI is not installed, the process cannot be
        spawned) leaves no trace: not in the roster, not in the hub, so the
        same name can be tried again.
        """
        check_name(name)
        if program not in programs.PROGRAMS:
            raise HubError(f"program must be one of {', '.join(programs.PROGRAMS)}")
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise HubError("folder must be an existing absolute path")
        cleaned_args = check_extra_args(extra_args)
        model, effort = clean_choice(program, model, effort)
        key = name.lower()
        if key in self.agents:
            raise HubError(f"an agent named {name} already exists")
        agent = Agent(name, program, os.path.normpath(cwd), extra_args=cleaned_args,
                      model=model, effort=effort)
        self.agents[key] = agent  # start() finds the agent here.
        try:
            if start:
                self.start(name, resume=resume, rows=rows, cols=cols)
            else:
                self.hub.register(name, program=program, cwd=agent.cwd)
        except BaseException:
            del self.agents[key]
            self.sessions.pop(key, None)
            raise
        self.save()
        return agent

    def update_extra_args(self, name: str, extra_args: list[str] | None) -> Agent:
        agent = self.get(name)
        agent.extra_args = check_extra_args(extra_args)
        self.save()
        return agent

    def reorder(self, names: list[str]) -> list[str]:
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise HubError("names must be a list of agent names")
        reordered: dict[str, Agent] = {}
        for raw in names:
            key = raw.lower()
            if key in self.agents and key not in reordered:
                reordered[key] = self.agents[key]
        for key, agent in self.agents.items():
            if key not in reordered:
                reordered[key] = agent
        self.agents = reordered
        self.save()
        return [agent.name for agent in self.agents.values()]

    def remove(self, name: str) -> None:
        agent = self.get(name)
        self.stop(agent.name)
        _clear_agent_pid(agent.name)
        self.sessions.pop(agent.name.lower(), None)
        del self.agents[agent.name.lower()]
        self.models_used.pop(agent.name.lower(), None)
        self.save()

    # Terminals ----------------------------------------------------------

    def session(self, name: str) -> Session:
        agent = self.get(name)
        key = agent.name.lower()
        if key not in self.sessions:
            self.sessions[key] = Session(agent.name, self.loop, agent.program)
        return self.sessions[key]

    def start(self, name: str, *, resume: bool = False, rows: int = 30, cols: int = 120) -> Session:
        agent = self.get(name)
        session = self.session(name)
        if session.status == "running":
            return session
        launch = self.builder(agent.program, agent.name, resume=resume,
                              conversation=agent.conversation, model=agent.model, effort=agent.effort,
                              hub_db=self.hub_db, host_url=self.host_url,
                              host_token=self.host_token, extra_args=agent.extra_args)
        session.start(launch, agent.cwd, rows, cols)
        # Only a terminal that is up joins the hub (its MCP server, started by
        # the CLI, registers too, but takes longer).
        self.hub.register(agent.name, program=agent.program, cwd=agent.cwd)
        if launch.conversation != agent.conversation:
            agent.conversation = launch.conversation
            self.save()
        return session

    def conversation_seen(self, name: str, conversation: str) -> None:
        """The agent is now in ``conversation`` (a Claude hook reported it)."""
        agent = self.agents.get(str(name).lower())
        if agent is not None and conversations.valid(conversation, agent.program) and self.own(agent, conversation):
            conversation = conversations.normalize(conversation)
            if agent.conversation != conversation:
                agent.conversation = conversation
                self.save()

    @staticmethod
    def own(agent: Agent, conversation: str) -> bool:
        adapter = adapters.find_adapter(agent.program)
        return adapter is None or adapter.own_conversation(conversation)

    def track_conversations(self) -> None:
        """Run each adapter's background conversation tracker (blocking)."""
        for adapter in adapters.all_adapters():
            adapter.track_conversations(self)

    def track_models(self) -> None:
        """Note the model and effort each agent really answers with (blocking).

        It may differ from the one it was created with: that is often left
        blank, and /model or /effort changes it.
        """
        for key, agent in list(self.agents.items()):
            conversation, session = agent.conversation, self.sessions.get(key)
            stopped = session is None or session.status != "running"  # Before reading, not after.
            known = self.models_used.get(key)
            if stopped and known and known[0] is agent and known[1] == conversation and known[3]:
                continue  # Its transcript does not grow any more.
            adapter = adapters.find_adapter(agent.program)
            model = adapter.model_used(conversation) if adapter else (None, None)
            self.models_used[key] = (agent, conversation, model, stopped)

    def track_agy(self) -> None:
        """Give each running Antigravity agent the conversation it just began."""
        adapters.AGY.track_conversations(self)

    def stop(self, name: str) -> None:
        session = self.sessions.get(self.get(name).name.lower())
        if session is not None:
            session.stop()

    def stop_all(self) -> None:
        for session in self.sessions.values():
            session.stop()

    def _model_used(self, key: str, agent: Agent) -> tuple[str | None, str | None]:
        known = self.models_used.get(key)
        return known[2] if known and known[0] is agent and known[1] == agent.conversation else (None, None)

    def snapshot(self) -> list[dict]:
        unread = {a["name"].lower(): a["unread"] for a in self.hub.agents()}
        out = []
        for key, agent in self.agents.items():
            session = self.sessions.get(key)
            act = session.activity if session else "stopped"
            model_used, effort_used = self._model_used(key, agent)
            attn_text = (activity.dialog_excerpt(session.screen_rows(), program=agent.program)
                         if session and session.status == "running" and act == "attention"
                         else None)
            out.append(dict(asdict(agent),
                            status=session.status if session else "stopped",
                            exit_code=session.exit_code if session else None,
                            started_ts=session.started_ts if session else None,
                            last_output=session.last_output if session else None,
                            activity=act,
                            model_used=model_used, effort_used=effort_used,
                            attention_text=attn_text or None,
                            unread=unread.get(key, 0), queued=self.queued.get(key, 0),
                            waiting=self.waiting.get(key), paused=key in self.paused))
        return out
