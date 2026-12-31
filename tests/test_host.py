"""The host: request guard, roster, and a real ConPTY terminal over WebSocket.

A stand-in Python program plays the agent, so no agent CLI is started.
Windows only (ConPTY via pywinpty).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))

try:
    import winpty  # noqa: F401
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    winpty = None

from host import programs  # noqa: E402

ECHO = ("import sys\nprint('READY', flush=True)\n"
        "for line in sys.stdin:\n    print('GOT ' + line.strip().upper(), flush=True)\n")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(sys.platform == "win32" and winpty is not None, "needs Windows and pywinpty")
class HostTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from host.server import make_app

        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("ORRERY_WIN_STATE")
        os.environ["ORRERY_WIN_STATE"] = self.tmp.name
        self.launches = []

        def builder(program, name, **kwargs):
            self.launches.append((program, name, kwargs))
            return programs.Launch(argv=[sys.executable, "-u", "-c", ECHO], env=dict(os.environ))

        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        app = make_app(self.port, str(Path(self.tmp.name) / "hub.db"), builder=builder, check_agy=False)
        self.app = app
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
        self.http = aiohttp.ClientSession(headers={"X-Orrery": "1"})

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()
        if self.old_state is None:
            os.environ.pop("ORRERY_WIN_STATE", None)
        else:
            os.environ["ORRERY_WIN_STATE"] = self.old_state
        self.tmp.cleanup()

    async def post(self, path, body=None, **kwargs):
        async with self.http.post(self.base + path, json=body or {}, **kwargs) as response:
            return response.status, await response.json()

    async def test_guard_rejects_cross_site_requests(self):
        async with aiohttp.ClientSession() as bare:
            async with bare.post(self.base + "/api/agents", json={}) as response:
                self.assertEqual(response.status, 403)  # No X-Orrery header.
        status, _ = await self.post("/api/agents", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        async with self.http.get(self.base + "/api/state", headers={"Host": "evil.example"}) as response:
            self.assertEqual(response.status, 403)  # DNS rebinding.
        async with self.http.get(self.base + "/api/state",
                                 headers={"Origin": f"http://localhost:{self.port}"}) as response:
            self.assertEqual(response.status, 200)

    async def test_guard_allows_configured_remote_hosts(self):
        from host.server import SETTINGS

        self.app[SETTINGS]["allow_hosts"] = ["MyPC.tail1234.ts.net.", "100.64.1.2"]
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "mypc.tail1234.ts.net", "Origin": "https://mypc.tail1234.ts.net"},
        ) as response:
            self.assertEqual(response.status, 200)
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": f"100.64.1.2:{self.port}", "Origin": f"http://100.64.1.2:{self.port}"},
        ) as response:
            self.assertEqual(response.status, 200)
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "mypc.tail1234.ts.net", "Origin": "https://evil.example"},
        ) as response:
            self.assertEqual(response.status, 403)
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "other.tail1234.ts.net"},
        ) as response:
            self.assertEqual(response.status, 403)

    async def test_guard_enforces_token_and_blocks_funnel(self):
        from host import server
        from host.server import SETTINGS, TOKEN_COOKIE

        self.app[SETTINGS]["allow_hosts"] = ["mypc.tail1234.ts.net"]
        self.app[SETTINGS]["auth_token"] = "secret-token-123"

        # Remote host without token -> 403.
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "mypc.tail1234.ts.net"},
        ) as response:
            self.assertEqual(response.status, 403)
            self.assertEqual((await response.json())["error"], "auth_required")

        # Loopback without token is also 403 (never exempted when remote is enabled).
        async with self.http.get(self.base + "/api/state") as response:
            self.assertEqual(response.status, 403)

        # probe() still recognizes the running ORRERY host even when auth is enabled.
        loop = asyncio.get_running_loop()
        self.assertEqual(await loop.run_in_executor(None, server.probe, self.port), "orrery")

        # Valid X-Orrery-Token header -> 200 (used by local hooks).
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "mypc.tail1234.ts.net", "X-Orrery-Token": "secret-token-123"},
        ) as response:
            self.assertEqual(response.status, 200)

        # Funnel header -> 403 even with a valid token.
        async with self.http.get(
            self.base + "/api/state",
            headers={
                "Host": "mypc.tail1234.ts.net",
                "X-Orrery-Token": "secret-token-123",
                "Tailscale-Funnel-Request": "1",
            },
        ) as response:
            self.assertEqual(response.status, 403)
            self.assertEqual((await response.json())["error"], "funnel_not_allowed")

        # Unauthenticated GET / returns a helpful HTML page (not raw JSON).
        async with self.http.get(
            self.base + "/",
            headers={"Host": "mypc.tail1234.ts.net"},
        ) as response:
            self.assertEqual(response.status, 403)
            self.assertEqual(response.content_type, "text/html")
            self.assertIn("?token=", await response.text())

        # First visit with ?token=... sets HttpOnly Lax Secure cookie and strips token from URL.
        async with self.http.get(
            self.base + "/?token=secret-token-123&agent=alice",
            headers={"Host": "mypc.tail1234.ts.net", "X-Forwarded-Proto": "https"},
            allow_redirects=False,
        ) as response:
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["Location"], "/?agent=alice")
            set_cookie = response.headers.get("Set-Cookie", "")
            self.assertIn(f"{TOKEN_COOKIE}=secret-token-123", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertIn("Max-Age=", set_cookie)
            self.assertIn("Secure", set_cookie)

        # Subsequent request with cookie -> 200.
        async with self.http.get(
            self.base + "/api/state",
            headers={"Host": "mypc.tail1234.ts.net", "Cookie": f"{TOKEN_COOKIE}=secret-token-123"},
        ) as response:
            self.assertEqual(response.status, 200)

    async def test_pick_folder_rejects_remote_request(self):
        from host.server import SETTINGS

        self.app[SETTINGS]["allow_hosts"] = ["mypc.tail1234.ts.net"]
        status, data = await self.post(
            "/api/pick-folder",
            dict(initial=""),
            headers={"Host": "mypc.tail1234.ts.net", "Origin": "https://mypc.tail1234.ts.net"},
        )
        self.assertEqual(status, 409)
        self.assertIn("error", data)

    async def test_mobile_page_and_http_submit_input_and_history(self):
        from host.server import MANAGER, SETTINGS, TOKEN_COOKIE

        async with self.http.get(self.base + "/mobile") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "text/html")

        # Token flow also works on /mobile.
        self.app[SETTINGS]["auth_token"] = "tok-mob"
        async with self.http.get(self.base + "/mobile?token=tok-mob", allow_redirects=False) as response:
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["Location"], "/mobile")
            self.assertIn(f"{TOKEN_COOKIE}=tok-mob", response.headers.get("Set-Cookie", ""))
        self.app[SETTINGS]["auth_token"] = None

        # Create a stopped agy agent -> history supported (empty until transcript exists), submit/input -> 409.
        status, _ = await self.post("/api/agents", dict(
            name="mobagy", program="agy", cwd=self.tmp.name, start=False))
        self.assertEqual(status, 200)
        async with self.http.get(self.base + "/api/agents/mobagy/history") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"supported": True, "messages": []})

        # Once agy has a conversation transcript, /history returns its turns.
        cid = "55555555-5555-5555-5555-555555555555"
        brain = Path(self.tmp.name) / "agy_brain"
        tpath = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text(
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-05T03:00:00Z", "content": "hi agy"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T03:00:01Z", "content": "hello!"}) + "\n",
            encoding="utf-8",
        )
        self.app[MANAGER].conversation_seen("mobagy", cid)
        old_brain = os.environ.get("ORRERY_AGY_BRAIN")
        os.environ["ORRERY_AGY_BRAIN"] = str(brain)
        try:
            async with self.http.get(self.base + "/api/agents/mobagy/history") as response:
                self.assertEqual(response.status, 200)
                hdata = await response.json()
            self.assertTrue(hdata["supported"])
            self.assertEqual([(m["role"], m["text"]) for m in hdata["messages"]],
                             [("user", "hi agy"), ("assistant", "hello!")])
        finally:
            if old_brain is None:
                os.environ.pop("ORRERY_AGY_BRAIN", None)
            else:
                os.environ["ORRERY_AGY_BRAIN"] = old_brain
        status, _ = await self.post("/api/agents/mobagy/submit", dict(text="hi"))
        self.assertEqual(status, 409)
        status, _ = await self.post("/api/agents/mobagy/input", dict(data="\x1b"))
        self.assertEqual(status, 409)

        # Running agent receives HTTP submit and input.
        status, _ = await self.post("/api/agents", dict(
            name="mobe", program="claude", cwd=self.tmp.name, start=True))
        self.assertEqual(status, 200)
        status, _ = await self.post("/api/agents/mobe/submit", dict(text="hello mobile"))
        self.assertEqual(status, 200)
        status, _ = await self.post("/api/agents/mobe/input", dict(data="1\r"))
        self.assertEqual(status, 200)
        # Wait briefly for ECHO to output GOT HELLO MOBILE.
        for _ in range(30):
            async with self.http.get(self.base + "/api/agents/mobe/screen") as response:
                rows = "\n".join((await response.json())["rows"])
            if "GOT HELLO MOBILE" in rows:
                break
            await asyncio.sleep(0.1)
        self.assertIn("GOT HELLO MOBILE", rows)
        await self.post("/api/agents/mobe/stop")

    async def test_http_submit_preserves_ws_viewer_owner(self):
        from host.server import MANAGER

        status, _ = await self.post("/api/agents", dict(
            name="own1", program="claude", cwd=self.tmp.name, start=True))
        self.assertEqual(status, 200)
        session = self.app[MANAGER].session("own1")

        async with self.http.ws_connect(self.base.replace("http", "ws") + "/ws/own1") as ws:
            await ws.receive_json(timeout=5)  # hello
            # Viewer claims ownership via resize.
            await ws.send_json(dict(type="resize", rows=30, cols=100))
            for _ in range(20):
                if session.owner is not None:
                    break
                await asyncio.sleep(0.05)
            owner_before = session.owner
            self.assertIsNotNone(owner_before)

            # HTTP submit must NOT clear session.owner.
            status, _ = await self.post("/api/agents/own1/submit", dict(text="from phone"))
            self.assertEqual(status, 200)
            self.assertIs(session.owner, owner_before)

            # Escape-only input (e.g. Up arrow) from the WS viewer is still forwarded.
            written = []
            orig_write = session.write
            session.write = lambda data, **kw: (written.append(data), orig_write(data, **kw))
            try:
                await ws.send_json(dict(type="input", data="\x1b[A"))
                for _ in range(20):
                    if "\x1b[A" in written:
                        break
                    await asyncio.sleep(0.05)
                self.assertIn("\x1b[A", written)
            finally:
                session.write = orig_write
        await self.post("/api/agents/own1/stop")

    async def test_second_start_finds_the_running_host(self):
        from host import server

        loop = asyncio.get_running_loop()
        self.assertEqual(await loop.run_in_executor(None, server.probe, self.port), "orrery")
        self.assertEqual(await loop.run_in_executor(None, server.probe, free_port()), "free")
        other = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        try:
            port = other.sockets[0].getsockname()[1]
            self.assertEqual(await loop.run_in_executor(None, server.probe, port), "other")
        finally:
            other.close()

    async def test_graph_is_on_both_pages_with_what_it_needs(self):
        for page in ("/", "/mobile"):
            async with self.http.get(self.base + page) as response:
                text = await response.text()
            self.assertIn("/web/graph.js", text)
            self.assertIn("/web/graph.css", text)
        for path in ("/web/graph.js", "/web/graph.css", "/icons/anthropic.svg", "/favicon.svg"):
            async with self.http.get(self.base + path) as response:
                self.assertEqual(response.status, 200, path)
        async with self.http.get(self.base + "/api/state") as response:
            self.assertIsNone((await response.json())["node"])  # Not paired: this PC has no name.

    async def test_state_tells_the_model_in_use(self):
        from unittest import mock

        from host.server import MANAGER

        manager = self.app[MANAGER]
        agent = manager.create("alice", "claude", self.tmp.name, model="opus", effort="low")
        agent.conversation = "one"

        async def shown():
            async with self.http.get(self.base + "/api/state") as response:
                (row,) = (await response.json())["agents"]
            return row["model"], row["effort"], row["model_used"], row["effort_used"]

        self.assertEqual(await shown(), ("opus", "low", None, None))  # It has not answered yet.
        with mock.patch("host.adapters.CLAUDE.model_used", return_value=("claude-x", "high")) as used:
            manager.track_models()
            manager.track_models()
        self.assertEqual(used.call_count, 1)  # Stopped: read once.
        self.assertEqual(await shown(), ("opus", "low", "claude-x", "high"))
        agent.conversation = "two"
        self.assertEqual(await shown(), ("opus", "low", None, None))

    async def test_effort_is_kept_for_the_next_start(self):
        from host.server import MANAGER
        from host.sessions import Manager

        status, _ = await self.post("/api/agents", dict(name="alice", program="claude", cwd=self.tmp.name,
                                                        model="opus", effort="low"))
        self.assertEqual(status, 200)
        self.assertEqual((self.launches[-1][2]["model"], self.launches[-1][2]["effort"]), ("opus", "low"))
        for program, effort in (("claude", "turbo"), ("opencode", "low")):
            status, answer = await self.post("/api/agents", dict(name="bob", program=program, cwd=self.tmp.name,
                                                                 effort=effort))
            self.assertEqual(status, 400, answer)
        manager = self.app[MANAGER]
        again = Manager(manager.loop, hub_db=manager.hub_db)
        try:
            self.assertEqual((again.agents["alice"].model, again.agents["alice"].effort), ("opus", "low"))
        finally:
            again.hub.close()

    async def test_a_restart_keeps_choices_before_the_models_are_known(self):
        import json
        from unittest import mock

        from host import adapters
        from host.server import MANAGER
        from host.sessions import Manager

        manager = self.app[MANAGER]
        listed = [dict(id="gemini-a", label="A", efforts=["low", "xhigh"])]
        with mock.patch.object(adapters.AGY, "_models", listed):
            manager.create("alice", "agy", self.tmp.name, model="gemini-a", effort="xhigh")
        rows = json.loads(manager.path.read_text(encoding="utf-8"))
        rows += [dict(rows[0], name="bob", model="gemini-a-xhigh", effort=None),  # As 1.5.2 first saved it.
                 dict(rows[0], name="carol", program="claude", model="opus", effort="gone")]
        manager.path.write_text(json.dumps(rows), encoding="utf-8")
        with mock.patch.object(adapters.AGY, "_models", []):  # agy models takes a while after the start.
            again = Manager(manager.loop, hub_db=manager.hub_db)
        try:
            self.assertEqual({a.name: (a.model, a.effort) for a in again.agents.values()},
                             {"alice": ("gemini-a", "xhigh"), "bob": ("gemini-a", "xhigh"), "carol": ("opus", None)})
        finally:
            again.hub.close()

    async def test_the_last_answer_before_a_stop_still_tells_its_model(self):
        from types import SimpleNamespace
        from unittest import mock

        from host.server import MANAGER

        manager = self.app[MANAGER]
        manager.create("alice", "claude", self.tmp.name)
        session = manager.sessions["alice"] = SimpleNamespace(status="running", stop=lambda: None)
        with mock.patch("host.adapters.CLAUDE.model_used", side_effect=[(None, None), ("claude-x", None)]) as used:
            manager.track_models()
            session.status = "exited"  # It answered and stopped since that scan.
            manager.track_models()
            manager.track_models()
        self.assertEqual(used.call_count, 2)
        self.assertEqual(manager.models_used["alice"][2], ("claude-x", None))
        manager.sessions.pop("alice")

    async def test_a_new_agent_does_not_take_over_its_namesakes_model(self):
        from unittest import mock

        from host.server import MANAGER

        manager = self.app[MANAGER]
        manager.create("alice", "claude", self.tmp.name)

        def replaced_meanwhile(conversation):
            manager.remove("alice")
            manager.create("alice", "claude", self.tmp.name)
            return "claude-old", None

        with mock.patch("host.adapters.CLAUDE.model_used", side_effect=replaced_meanwhile):
            manager.track_models()
        self.assertEqual(manager._model_used("alice", manager.agents["alice"]), (None, None))
        with mock.patch("host.adapters.CLAUDE.model_used", return_value=("claude-new", None)):
            manager.track_models()
        self.assertEqual(manager._model_used("alice", manager.agents["alice"]), ("claude-new", None))
        manager.remove("alice")
        self.assertNotIn("alice", manager.models_used)

    async def test_blank_name_gets_an_unused_scientist(self):
        from host import portraits
        from host.server import MANAGER

        scientists = {s.lower() for s in portraits.stems()}
        self.app[MANAGER].hub.register("Curie")  # Known to the hub only, e.g. removed with mail left.
        names = []
        for _ in range(3):
            status, data = await self.post("/api/agents", dict(
                name="  ", program="claude", cwd=self.tmp.name, start=False))
            self.assertEqual(status, 200, data)
            names.append(data["name"])
        self.assertTrue({n.lower() for n in names} <= scientists, names)
        self.assertEqual(len({n.lower() for n in names}), 3)
        self.assertNotIn("curie", {n.lower() for n in names})
        async with self.http.get(self.base + "/api/state") as response:
            agents = (await response.json())["agents"]
        self.assertEqual({a["name"]: a["portrait"] for a in agents}, {n: n for n in names})

    async def test_pick_folder_answers_with_the_choice(self):
        from host.server import SETTINGS

        asked = []
        release = asyncio.Event()
        loop = asyncio.get_running_loop()

        def picker(initial):
            asked.append(initial)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(10)
            return r"C:\chosen"

        self.app[SETTINGS]["picker"] = picker
        first = asyncio.create_task(self.post("/api/pick-folder", dict(initial=r"C:\start")))
        while not asked:
            await asyncio.sleep(0.01)
        status, data = await self.post("/api/pick-folder")
        self.assertEqual(status, 409, data)  # One dialog at a time.
        release.set()
        self.assertEqual(await first, (200, dict(ok=True, path=r"C:\chosen")))
        self.assertEqual(asked, [r"C:\start"])

        self.app[SETTINGS]["picker"] = lambda initial: None
        self.assertEqual(await self.post("/api/pick-folder"), (200, dict(ok=True, path=None)))

    async def test_create_validates(self):
        status, data = await self.post("/api/agents", dict(name="9bad", program="claude", cwd=self.tmp.name))
        self.assertEqual(status, 400)
        status, data = await self.post("/api/agents", dict(name="a", program="vim", cwd=self.tmp.name))
        self.assertEqual(status, 400)
        status, data = await self.post("/api/agents", dict(name="a", program="claude", cwd="relative"))
        self.assertEqual(status, 400)
        status, data = await self.post("/api/agents", dict(
            name="a", program="opencode", cwd=self.tmp.name, model="x" * 201))
        self.assertEqual(status, 400)

    async def test_opencode_agent_persists_model_and_interrupt(self):
        status, data = await self.post("/api/agents", dict(
            name="curie", program="opencode", cwd=self.tmp.name, model="ollama/qwen3:32b", start=True))
        self.assertEqual(status, 200, data)
        self.assertEqual(self.launches[0][:2], ("opencode", "curie"))
        self.assertEqual(self.launches[0][2]["model"], "ollama/qwen3:32b")

        async with self.http.get(self.base + "/api/state") as response:
            state = await response.json()
        self.assertIn("opencode", state["programs"])
        self.assertIsInstance(state["opencode_models"], list)
        (agent,) = state["agents"]
        self.assertEqual((agent["program"], agent["model"]), ("opencode", "ollama/qwen3:32b"))

        roster = json.loads((Path(self.tmp.name) / "agents.json").read_text(encoding="utf-8"))
        self.assertEqual(roster[0]["model"], "ollama/qwen3:32b")

        # HTTP /interrupt works for running agents (used by mobile UI).
        status, data = await self.post("/api/agents/curie/interrupt")
        self.assertEqual(status, 200, data)
        await self.post("/api/agents/curie/stop")

        # OpenCode needs double-Esc while busy, but single-Esc for dialog or idle.
        from host.sessions import Session
        session = Session("curie", asyncio.get_running_loop(), "opencode")
        session.status = "running"
        written = []
        session.write = lambda d, user=True: written.append(d)
        session.screen_rows = lambda: ["  esc interrupt"]
        await session.interrupt(object())
        self.assertEqual(written, ["\x1b", "\x1b"])

        written.clear()
        session.screen_rows = lambda: ["  Permission required", "  Allow once   Reject"]
        await session.interrupt(object())
        self.assertEqual(written, ["\x1b"])

        written.clear()
        session.screen_rows = lambda: ["  ╹" + "▀" * 30, "  …/work  shift+tab agents  ctrl+p commands"]
        await session.interrupt(object())
        self.assertEqual(written, ["\x1b"])

    async def test_failed_start_leaves_no_agent(self):
        """A CLI that cannot start: an error, and the name stays free for another try."""
        from host.server import MANAGER

        manager = self.app[MANAGER]
        working = manager.builder

        def missing(program, name, **kwargs):
            raise FileNotFoundError(f"{program} was not found")

        manager.builder = missing
        status, data = await self.post("/api/agents", dict(name="ghost", program="agy", cwd=self.tmp.name))
        self.assertEqual((status, data), (400, dict(error="agy was not found")))
        self.assertNotIn("ghost", manager.agents)
        self.assertNotIn("ghost", manager.sessions)
        self.assertNotIn("ghost", {a["name"] for a in manager.hub.agents()})
        self.assertFalse(manager.path.exists() and "ghost" in manager.path.read_text(encoding="utf-8"))

        def unspawnable(program, name, **kwargs):  # Found, but the process cannot start.
            return programs.Launch(argv=[str(Path(self.tmp.name) / "nothing.exe")], env=dict(os.environ))

        manager.builder = unspawnable
        status, data = await self.post("/api/agents", dict(name="ghost", program="agy", cwd=self.tmp.name))
        self.assertIn(status, (400, 500), data)  # pywinpty reports it as FileNotFoundError.
        self.assertNotIn("ghost", manager.agents)
        self.assertNotIn("ghost", {a["name"] for a in manager.hub.agents()})

        manager.builder = working
        status, data = await self.post("/api/agents", dict(name="ghost", program="agy", cwd=self.tmp.name))
        self.assertEqual(status, 200, data)
        self.assertIn("ghost", manager.agents)
        self.assertIn("ghost", {a["name"] for a in manager.hub.agents()})
        self.assertIn("ghost", manager.path.read_text(encoding="utf-8"))
        manager.stop("ghost")

    async def test_terminal_round_trip_and_replay(self):
        status, data = await self.post("/api/agents", dict(
            name="echo", program="agy", cwd=self.tmp.name, start=True, rows=24, cols=80))
        self.assertEqual(status, 200, data)
        self.assertEqual(self.launches[0][:2], ("agy", "echo"))

        async with self.http.ws_connect(self.base + "/ws/echo") as ws:
            hello = await ws.receive_json(timeout=10)
            self.assertEqual(hello["type"], "hello")
            await self.read_until(ws, "READY")
            await ws.send_str(json.dumps(dict(type="resize", rows=30, cols=100)))
            await ws.send_str(json.dumps(dict(type="input", data="hello\r")))
            await self.read_until(ws, "GOT HELLO")
            await ws.send_str(json.dumps(dict(type="submit", text="from composer")))
            await self.read_until(ws, "GOT FROM COMPOSER")

        async with self.http.get(self.base + "/api/state") as response:
            state = await response.json()
        (agent,) = state["agents"]
        self.assertEqual((agent["name"], agent["status"]), ("echo", "running"))

        async with self.http.ws_connect(self.base + "/ws/echo") as ws:  # A late viewer.
            await ws.receive_json(timeout=10)
            replay = await ws.receive_json(timeout=10)
            self.assertIn("GOT HELLO", replay["data"])
            status, _ = await self.post("/api/agents/echo/stop")
            self.assertEqual(status, 200)
            while True:
                message = await ws.receive_json(timeout=15)
                if message["type"] == "exit":
                    break

        roster = json.loads((Path(self.tmp.name) / "agents.json").read_text(encoding="utf-8"))
        self.assertEqual(roster[0]["name"], "echo")
        async with self.http.delete(self.base + "/api/agents/echo") as response:
            self.assertEqual(response.status, 200)
        async with self.http.get(self.base + "/api/state") as response:
            self.assertEqual((await response.json())["agents"], [])

    async def test_extra_args_create_update_and_launch(self):
        status, created = await self.post(
            "/api/agents",
            dict(name="tuned", program="agy", cwd=self.tmp.name, start=True,
                 extra_args=["--model", "gemini-2.5-pro"]),
        )
        self.assertEqual(status, 200, created)
        self.assertEqual(self.launches[-1][2].get("extra_args"), ["--model", "gemini-2.5-pro"])

        pid_path = Path(self.tmp.name) / "agents" / "tuned" / "pid"
        self.assertTrue(pid_path.is_file())
        self.assertGreater(int(pid_path.read_text(encoding="utf-8").strip()), 0)

        async with self.http.patch(
            self.base + "/api/agents/tuned",
            json=dict(extra_args=["--model", "claude-opus"]),
        ) as resp:
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertEqual(body["extra_args"], ["--model", "claude-opus"])
            self.assertTrue(body["restart_required"])

        async with self.http.patch(
            self.base + "/api/agents/tuned",
            json=dict(extra_args="not-a-list"),
        ) as resp:
            self.assertEqual(resp.status, 400)

        await self.post("/api/agents/tuned/stop")
        await asyncio.sleep(0.2)
        status, _ = await self.post("/api/agents/tuned/start")
        self.assertEqual(status, 200)
        self.assertEqual(self.launches[-1][2].get("extra_args"), ["--model", "claude-opus"])

    async def test_reorder_agents_persists_and_copy_buttons_served(self):
        from host.sessions import Manager

        for name in ("charlie", "alice", "bob"):
            status, _ = await self.post("/api/agents", dict(name=name, program="claude", cwd=self.tmp.name))
            self.assertEqual(status, 200)

        async with self.http.get(self.base + "/api/state") as resp:
            self.assertEqual([a["name"] for a in (await resp.json())["agents"]], ["charlie", "alice", "bob"])

        # Reorder with partial list + duplicate + unknown: omitted agents stay at the tail.
        status, data = await self.post("/api/agents/reorder", dict(names=["bob", "unknown", "bob", "charlie"]))
        self.assertEqual(status, 200)
        self.assertEqual(data["order"], ["bob", "charlie", "alice"])

        async with self.http.get(self.base + "/api/state") as resp:
            self.assertEqual([a["name"] for a in (await resp.json())["agents"]], ["bob", "charlie", "alice"])

        # Persisted in agents.json across restarts.
        reloaded = Manager(asyncio.get_running_loop(), hub_db=str(Path(self.tmp.name) / "hub.db"))
        try:
            self.assertEqual([a["name"] for a in reloaded.snapshot()], ["bob", "charlie", "alice"])
        finally:
            reloaded.hub.close()

        # Validation rejects missing or non-string lists.
        status, _ = await self.post("/api/agents/reorder", {})
        self.assertEqual(status, 400)
        status, _ = await self.post("/api/agents/reorder", dict(names="bob"))
        self.assertEqual(status, 400)
        status, _ = await self.post("/api/agents/reorder", dict(names=["bob", 123]))
        self.assertEqual(status, 400)

        # Copy buttons are present in both desktop and mobile HTML.
        async with self.http.get(self.base + "/") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("btn-copy-name", await resp.text())
        async with self.http.get(self.base + "/mobile") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("m-btn-copy-name", await resp.text())

    async def read_until(self, ws, needle, timeout=15):
        seen = ""
        deadline = asyncio.get_running_loop().time() + timeout
        while needle not in seen:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self.fail(f"{needle!r} not seen in {seen[-500:]!r}")
            message = await ws.receive_json(timeout=remaining)
            if message["type"] == "output":
                seen += message["data"]
        return seen


class ShutdownTest(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_every_task_and_survives_a_failed_startup(self):
        from unittest import mock
        from host import server

        ended = []

        async def work(name):
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.01)
                ended.append(name)

        for names in (["dispatcher_task"], ["dispatcher_task", "tracker_task", "peer_task"]):
            with self.subTest(names=names):
                ended.clear()
                tasks = {name: asyncio.create_task(work(name)) for name in names}
                await asyncio.sleep(0)
                manager = mock.Mock()
                manager.stop_all.side_effect = lambda: self.assertEqual(sorted(ended), sorted(names))
                await server.on_shutdown({server.SETTINGS: tasks, server.MANAGER: manager})
                manager.stop_all.assert_called_once()


class LauncherTest(unittest.TestCase):
    def test_npm_shim_resolves_to_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "node_modules" / "pkg" / "bin" / "tool.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            shim = Path(tmp) / "tool.cmd"
            shim.write_text('@ECHO off\n"%dp0%\\node_modules\\pkg\\bin\\tool.exe"   %*\n', encoding="utf-8")
            self.assertEqual(Path(programs.resolve_launcher(str(shim))), exe)
            self.assertEqual(programs.resolve_launcher(str(exe)), str(exe))

    def test_parent_session_markers_are_not_inherited(self):
        env = programs.clean_environment({
            "CLAUDECODE": "1", "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CODE_SESSION_ID": "x",
            "CLAUDE_CODE_MESSAGING_TOKEN": "t", "CLAUDE_CODE_ENTRYPOINT": "claude-vscode",
            "CLAUDE_PID": "1", "CLAUDE_CODE_GIT_BASH_PATH": "C:\\git\\bash.exe",
            "CLAUDE_CODE_USE_BEDROCK": "1", "PATH": "p"})
        self.assertEqual(env, {"CLAUDE_CODE_GIT_BASH_PATH": "C:\\git\\bash.exe",
                               "CLAUDE_CODE_USE_BEDROCK": "1", "PATH": "p"})

    def test_hub_registration_must_run_this_copy(self):
        server = Path("C:/Apps/orrery-windows/hub/mcp_server.py")
        header = "NAME        TYPE   STATUS   COMMAND/URL\n"
        here = header + r"orrery-hub  stdio  enabled  C:\py\python.exe c:\apps\Orrery-Windows\hub\mcp_server.py"
        moved = header + r"orrery-hub  stdio  enabled  C:\py\python.exe C:\old\orrery\windows\hub\mcp_server.py"
        other = header + r"orrery-hub-2  stdio  enabled  C:\py\python.exe C:\Apps\orrery-windows\hub\mcp_server.py"
        self.assertIs(programs.hub_registration(here, server), True)
        self.assertEqual(programs.hub_registration(moved, server), "other")
        self.assertIs(programs.hub_registration(other, server), False)
        self.assertIs(programs.hub_registration("", server), False)

    def test_claude_launch_carries_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = {k: os.environ.get(k) for k in ("ORRERY_WIN_STATE", "ORRERY_CLAUDE")}
            os.environ["ORRERY_WIN_STATE"] = tmp
            os.environ["ORRERY_CLAUDE"] = sys.executable
            try:
                launch = programs.build("claude", "alice", resume=True)
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertEqual(launch.env["ORRERY_AGENT"], "alice")
            self.assertNotIn("--continue", launch.argv)  # Could open someone else's conversation.
            self.assertEqual(launch.argv[launch.argv.index("--session-id") + 1], launch.conversation)
            config = json.loads(Path(launch.argv[launch.argv.index("--mcp-config") + 1]).read_text())
            self.assertEqual(config["mcpServers"]["orrery-hub"]["args"][-2:], ["--agent", "alice"])


class RemoteAccessTest(unittest.TestCase):
    def test_expand_allowed_host_variants(self):
        from host.server import _expand_allowed_host

        hosts, origins = _expand_allowed_host("https://MyPC.tail1234.ts.net./", 8791)
        self.assertEqual(hosts, {"mypc.tail1234.ts.net", "mypc.tail1234.ts.net:443", "mypc.tail1234.ts.net:8791"})
        self.assertIn("https://mypc.tail1234.ts.net", origins)
        self.assertIn("http://mypc.tail1234.ts.net:8791", origins)

        hosts, origins = _expand_allowed_host("100.64.1.2:8791", 8791)
        self.assertEqual(hosts, {"100.64.1.2:8791"})
        self.assertEqual(origins, {"http://100.64.1.2:8791", "https://100.64.1.2:8791"})

        self.assertEqual(_expand_allowed_host("   ", 8791), (set(), set()))

    def test_tailscale_info_parses_self_node(self):
        import types
        from host.server import tailscale_info

        payload = json.dumps({
            "Self": {
                "DNSName": "win-pc.tailabcd.ts.net.",
                "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.64.20.30"],
            }
        })
        dns, ip = tailscale_info(lambda: types.SimpleNamespace(returncode=0, stdout=payload, stderr=""))
        self.assertEqual((dns, ip), ("win-pc.tailabcd.ts.net", "100.64.20.30"))

        with self.assertRaises(RuntimeError):
            tailscale_info(lambda: types.SimpleNamespace(returncode=1, stdout="", stderr="not logged in"))
        with self.assertRaises(RuntimeError):
            tailscale_info(lambda: types.SimpleNamespace(returncode=0, stdout='{"Self": {}}', stderr=""))

    def test_plan_network_keeps_loopback_and_rejects_wildcard(self):
        from host.server import plan_network

        plan = plan_network(
            "192.168.1.5", [], tailscale=True,
            tailscale_fn=lambda: ("win-pc.tailabcd.ts.net", "100.64.20.30"),
        )
        self.assertEqual(plan.binds, ["127.0.0.1", "192.168.1.5", "100.64.20.30"])
        self.assertEqual(plan.allow_hosts, ["192.168.1.5", "win-pc.tailabcd.ts.net", "100.64.20.30"])
        self.assertTrue(plan.remote_enabled)
        self.assertIsNone(plan.warning)

        for bad in ("0.0.0.0", "::", "[::]"):
            with self.assertRaises(ValueError):
                plan_network(bad, [], tailscale=False)

        def fail():
            raise RuntimeError("not logged in")

        fallback = plan_network("127.0.0.1", [], tailscale=True, tailscale_fn=fail)
        self.assertEqual(fallback.binds, ["127.0.0.1"])
        self.assertEqual(fallback.allow_hosts, [])
        self.assertFalse(fallback.remote_enabled)
        self.assertIsNotNone(fallback.warning)

    def test_load_or_create_token_persists_and_rotates(self):
        from host.server import load_or_create_token

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "remote_token"
            t1 = load_or_create_token(path=path)
            self.assertTrue(path.is_file())
            self.assertEqual(load_or_create_token(path=path), t1)
            t2 = load_or_create_token(rotate=True, path=path)
            self.assertNotEqual(t1, t2)
            self.assertEqual(load_or_create_token(path=path), t2)

    def test_for_viewer_strips_clear_scrollback(self):
        from host.sessions import for_viewer

        self.assertEqual(for_viewer("a\x1b[2J\x1b[3J\x1b[Hb\x1b[3Jc"), "a\x1b[2J\x1b[Hbc")

    def test_late_terminal_replies_and_queries(self):
        from host.sessions import Session, without_queries

        self.assertEqual(without_queries("hi\x1b[?2027$p\x1b[?u!"), "hi!")

        class FakeProc:
            def __init__(self):
                self.written = []

            def write(self, data):
                self.written.append(data)

        loop = asyncio.new_event_loop()
        try:
            session = Session("agy1", loop, "agy")
            session.status = "running"
            session.proc = FakeProc()
            viewer = object()
            session.owner = viewer
            session.viewer_input(viewer, "\x1b[?2027;0$y")
            session.viewer_input(viewer, "\x1b[?1u")
            self.assertEqual(session.proc.written, [])
            session.viewer_input(viewer, "hello\x1b[?2027;0$y")
            self.assertEqual(session.proc.written, ["hello"])

            claude = Session("claude1", loop, "claude")
            claude.status = "running"
            claude.proc = FakeProc()
            claude.owner = viewer
            claude.viewer_input(viewer, "\x1b[?2027;0$y")
            claude.viewer_input(viewer, "\x1b[?1u")
            self.assertEqual(claude.proc.written, ["\x1b[?2027;0$y", "\x1b[?1u"])
        finally:
            loop.close()

    def test_write_ignores_closed_pty_eof(self):
        from host.sessions import Session

        class DeadProc:
            def write(self, data):
                raise EOFError("Pty is closed")

        loop = asyncio.new_event_loop()
        try:
            session = Session("dead", loop, "agy")
            session.status = "running"
            session.proc = DeadProc()
            session.write("hello\r")  # Must not raise.
        finally:
            loop.close()

    def test_submit_sets_injecting_while_sending(self):
        from host import sessions as sess_mod

        class FakeProc:
            def __init__(self, session):
                self.session = session
                self.states = []

            def write(self, data):
                self.states.append((data, self.session.injecting))

        async def run():
            loop = asyncio.get_running_loop()
            session = sess_mod.Session("s1", loop, "agy")
            session.status = "running"
            proc = FakeProc(session)
            session.proc = proc
            old_delay = sess_mod.ENTER_DELAY
            sess_mod.ENTER_DELAY = 0.01
            try:
                await asyncio.gather(
                    session.submit(object(), "first"),
                    session.submit(object(), "second"),
                )
            finally:
                sess_mod.ENTER_DELAY = old_delay
            self.assertFalse(session.injecting)
            self.assertEqual(
                proc.states,
                [("first", True), ("\r", True), ("second", True), ("\r", True)],
            )

        asyncio.run(run())

    def test_careful_input_heeds_the_question_on_the_screen(self):
        from unittest import mock
        from host import sessions as sess_mod

        async def run():
            session = sess_mod.Session("s1", asyncio.get_running_loop(), "claude")
            written, ask = [], "\x1b[2J\x1b[HDo you want to proceed?\r\n\u276f 1. Yes\r\n  2. No"
            session.proc = mock.Mock(write=written.append)

            async def answer(key, seen):
                asked = session.question()[0]
                problem, question = await session.answer(key, seen)
                self.assertEqual(question, asked)  # What goes on record.
                return problem

            self.assertEqual(await session.submit(None, "hi", careful=True), "not_running")
            self.assertEqual(session.question(), ("", ""))
            self.assertEqual(await answer("1", "x"), "not_running")
            session.status = "running"
            self.assertEqual(await answer("1", "x"), "no_question")
            self.assertEqual(written, [])
            with mock.patch.object(sess_mod, "ENTER_DELAY", 0.05):
                self.assertIsNone(await session.submit(None, "hi", careful=True))
                self.assertEqual(written, ["hi", "\r"])
                # The question comes up after the text and before its Enter.
                written.clear()
                late = asyncio.create_task(session.submit(None, "hi", careful=True))
                while not written:
                    await asyncio.sleep(0.01)
                session.stream.feed(ask)
                self.assertEqual(await late, "not_entered")
                self.assertEqual(written, ["hi"])
                self.assertFalse(session.injecting)
                written.clear()
                self.assertGreater(session.last_input, 0)
                self.assertEqual(await session.submit(None, "hi", careful=True), "needs_answer")
                session.stream.feed("\x1b[2J")  # Being redrawn: no question for a moment.
                drawn = asyncio.create_task(session.submit(None, "hi", careful=True))
                await asyncio.sleep(0.01)
                session.stream.feed(ask)
                self.assertEqual(await drawn, "needs_answer")
                self.assertEqual(written, [])
                text, seen = session.question()
                self.assertIn("proceed?", text)
                session.activity = "busy"  # Old by a second: the screen counts.
                self.assertEqual(await answer("1", "x"), "changed")
                self.assertEqual(session.question()[1], seen)
                session.write("\x1b[5;1R")  # A terminal's own answer is no one typing.
                written.clear()
                self.assertIsNone(await answer("\x1b[B", seen))
                self.assertEqual(await answer("1", seen), "changed")  # Even if it looks the same.
                self.assertEqual(await answer("1", session.question()[1]), None)
                self.assertEqual(written, ["\x1b[B", "1"])
                seen = session.question()[1]
                session.stream.feed(ask.replace("proceed", "delete it"))
                self.assertEqual(await answer("1", seen), "changed")
                seen = session.question()[1]
                session.write("\x1b[B")  # Someone there moves the selection, and it is not drawn yet.
                self.assertEqual(await answer("\r", seen), "changed")
                seen = session.question()[1]
                written.pop()
                session.write("2")  # Or answers first.
                self.assertEqual(await answer("1", seen), "changed")
                self.assertEqual(written, ["\x1b[B", "1", "2"])
                written[:] = ["1"]
                await session.submit(None, "hi")  # In front of the terminal nothing changes.
                self.assertEqual(written, ["1", "hi", "\r"])

        asyncio.run(run())

    def test_submit_and_type_notice_do_not_interleave(self):
        import types
        from host import sessions as sess_mod
        from host.dispatcher import Dispatcher

        class FakeProc:
            def __init__(self):
                self.written = []

            def write(self, data):
                self.written.append(data)

        async def run():
            loop = asyncio.get_running_loop()
            notified = []
            hub = types.SimpleNamespace(mark_notified=lambda mid, rec: notified.append((mid, rec)))
            manager = types.SimpleNamespace(hub=hub, sessions={})
            dispatcher = Dispatcher(manager, enter_delay=0.02)
            rows = [{"message_id": 1, "recipient": "s1", "sender": "alice",
                     "subject": "ping", "importance": "normal"}]

            # Case A: type_notice starts first, submit arrives mid-delay -> serialized cleanly.
            session = sess_mod.Session("s1", loop, "agy")
            session.status = "running"
            proc = FakeProc()
            session.proc = proc
            old_delay = sess_mod.ENTER_DELAY
            sess_mod.ENTER_DELAY = 0.02
            try:
                t1 = asyncio.create_task(dispatcher.type_notice(session, rows, before_submit=0.0))
                await asyncio.sleep(0.005)
                t2 = asyncio.create_task(session.submit(object(), "user prompt"))
                await asyncio.gather(t1, t2)
            finally:
                sess_mod.ENTER_DELAY = old_delay
            self.assertEqual(len(proc.written), 4)
            self.assertIn("alice", proc.written[0])
            self.assertEqual(proc.written[1], "\r")
            self.assertEqual(proc.written[2], "user prompt")
            self.assertEqual(proc.written[3], "\r")
            self.assertEqual(notified, [(1, "s1")])

            # Case B: submit acquires the lock first -> stale type_notice skips without mark_notified.
            notified.clear()
            session2 = sess_mod.Session("s2", loop, "agy")
            session2.status = "running"
            proc2 = FakeProc()
            session2.proc = proc2
            sess_mod.ENTER_DELAY = 0.02
            try:
                t1 = asyncio.create_task(session2.submit(object(), "user first"))
                await asyncio.sleep(0.005)
                t2 = asyncio.create_task(dispatcher.type_notice(session2, rows, before_submit=0.0))
                await asyncio.gather(t1, t2)
            finally:
                sess_mod.ENTER_DELAY = old_delay
            self.assertEqual(proc2.written, ["user first", "\r"])
            self.assertEqual(notified, [])
            self.assertFalse(session2.injecting)

        asyncio.run(run())

    def test_snapshot_includes_attention_text_only_when_attention(self):
        from host.sessions import Manager

        with tempfile.TemporaryDirectory() as tmp:
            old_state = os.environ.get("ORRERY_WIN_STATE")
            os.environ["ORRERY_WIN_STATE"] = tmp
            loop = asyncio.new_event_loop()
            manager = None
            try:
                manager = Manager(loop, hub_db=str(Path(tmp) / "hub.db"))
                manager.create("alice", "claude", tmp)
                session = manager.session("alice")
                session.status = "running"
                session.activity = "attention"
                session.screen_rows = lambda: ["", "Do you want to run rm -rf?", "❯ 1. Yes", "  2. No", ""]
                (snap,) = manager.snapshot()
                self.assertIn("Do you want to run rm -rf?", snap["attention_text"])
                self.assertIn("❯ 1. Yes", snap["attention_text"])

                session.activity = "idle"
                (snap_idle,) = manager.snapshot()
                self.assertIsNone(snap_idle["attention_text"])
            finally:
                if manager is not None:
                    manager.hub.close()
                loop.close()
                if old_state is None:
                    os.environ.pop("ORRERY_WIN_STATE", None)
                else:
                    os.environ["ORRERY_WIN_STATE"] = old_state


if __name__ == "__main__":
    unittest.main()
