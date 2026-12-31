"""Mail between paired PCs, and a view of their agents: the listener, and the loop that delivers.

The listener has a port of its own and serves only the paths below, over
mutual TLS (host/peers.py). The cockpit's port never serves them, and
nothing here types into a terminal.

    GET  /api/peer/agents              who can be written to here
    POST /api/peer/messages            one message
    GET  /api/peer/agents/{name}/view  an agent's conversation and screen

The view is for PCs with full access only ('peer access'). peers.json is read
for every such request, so access that is taken back ends with the next one.

Delivery is store-and-forward. ``Hub.send`` leaves mail for another PC in
the outbox; the loop here takes it over whenever that PC answers. A PC that
is off costs a retry now and then, and its mail arrives when it is back.
A message is sent again whenever the answer got lost, so the receiver tells
repeats by the message's uid.

Pairing changes reopen the listener only. The host must not restart for
them, because that would end every agent's terminal.
"""
from __future__ import annotations

import asyncio
import json
import ssl
import sys
import time

import aiohttp
from aiohttp import web

from host import peers
from hub.db import Hub, HubError, check_name, now as hub_now

PROTOCOL = 1
TICK = 1.0
ROSTER = 60.0            # How often each PC's list of agents is fetched.
FIRST_DELAY, MAX_DELAY = 5.0, 300.0
EXPIRE = 7 * 86400.0
REOPEN = 15.0            # The address may not exist yet, e.g. before Tailscale is up.
TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8)
MAX_AGENTS = 500
MAX_ANSWER = 1 << 20
MAX_VIEW = MAX_ANSWER - (1 << 16)  # Leaves room for the rest of the answer.


class Unreachable(Exception):
    """The other PC cannot take mail now; every message for it has to wait."""


class NotTrusted(Unreachable):
    """It will not get better by itself: a person has to pair again or update."""


class Busy(Exception):
    """This one message failed over there; try it again later."""


class Refused(Exception):
    """The other PC will never take this message."""


class NoView(Exception):
    """Why an agent there cannot be viewed, as one word for the page:

    not_paired, no_access, no_such_agent, outdated, offline, untrusted, failed
    """


def log(text: str) -> None:
    print(f"peer mail: {text}", file=sys.stderr, flush=True)


def tls_problem(exc: BaseException | None) -> str | None:
    """Why the two PCs do not trust each other, if that is what went wrong."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        text = str(exc).lower()
        if isinstance(exc, ssl.SSLCertVerificationError):
            if "expired" in text:
                return "its certificate has expired: run 'peer pair' there and join the new code here"
            return "its certificate is not the paired one: join its current code here"
        if "alert" in text and ("certificate" in text or "unknown ca" in text or "unknown_ca" in text):
            if "expired" in text:
                return "this PC's certificate has expired: run 'peer pair' here and join the new code there"
            return "it does not accept this PC: join this PC's current code there"
        exc = exc.__cause__ or exc.__context__ or getattr(exc, "os_error", None)
    return None


def fit(view: dict, limit: int) -> dict:
    """The view without its oldest messages, as far as its JSON would be over ``limit``."""
    messages = view["messages"]
    room = limit - len(json.dumps(dict(view, messages=[])))
    keep = 0
    for message in reversed(messages):
        room -= len(json.dumps(message)) + 2  # The separator.
        if room < 0:
            break
        keep += 1
    return dict(view, messages=messages[len(messages) - keep:])


def clean(message: dict) -> dict:
    """A message from another PC with only what the page draws, of the types it expects."""
    def text(value: object) -> str:
        return value if isinstance(value, str) else ""

    role, tools = message.get("role"), message.get("tools")
    return dict(role=role if role in ("user", "system") else "assistant", text=text(message.get("text")),
                ts=text(message.get("ts")),
                tools=[dict(name=text(tool.get("name")), summary=text(tool.get("summary")))
                       for tool in (tools if isinstance(tools, list) else ()) if isinstance(tool, dict)])


class Client:
    """Requests to one paired PC."""

    def __init__(self, peer: peers.Peer, identity=None):
        self.url = peers.base_url(peer.ip, peer.port)
        self.tls = peers.tls_context([peer], server=False, identity=identity)

    async def request(self, method: str, path: str, body: dict | None = None) -> dict:
        # A connection per request: one kept open would go stale when the other
        # side reopens. No proxy (trust_env is off) and no redirects.
        connector = aiohttp.TCPConnector(ssl=self.tls, force_close=True)
        try:
            async with aiohttp.ClientSession(connector=connector, timeout=TIMEOUT) as http:
                async with http.request(method, self.url + path, json=body, allow_redirects=False) as answer:
                    status, raw = answer.status, b""
                    async for chunk in answer.content.iter_chunked(1 << 16):
                        raw += chunk
                        if len(raw) > MAX_ANSWER:
                            raise Busy("the answer is too long")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            problem = tls_problem(exc)
            if problem:
                raise NotTrusted(problem) from exc
            # With TLS 1.3 the other side refuses our certificate only after our
            # half of the handshake, so all we may see is that it hangs up.
            if (isinstance(exc, (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError))
                    and not isinstance(exc, aiohttp.ClientConnectorError)):
                raise NotTrusted("it closes the connection. Unless it was just stopping, it does not accept "
                                 "this PC: join this PC's current code there") from exc
            raise Unreachable("it does not answer") from exc
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if status == 200 and isinstance(data, dict):
            return data
        if status == 403:
            raise NotTrusted("it does not accept this PC: join this PC's current code there")
        if status == 426:
            raise NotTrusted("the two PCs run versions of ORRERY that do not match: update both")
        if 400 <= status < 500 and status not in (408, 429):
            reason = data.get("error") if isinstance(data, dict) else None
            raise Refused(str(reason or f"HTTP {status}")[:200])
        raise Busy(f"HTTP {status}")

    async def agents(self) -> list[dict]:
        data = await self.request("GET", "/api/peer/agents")
        if data.get("protocol") != PROTOCOL:
            raise NotTrusted("the two PCs run versions of ORRERY that do not match: update both")
        rows = data.get("agents")
        if not isinstance(rows, list):  # Not "no agents": that would drop all we know of.
            raise Busy("unexpected answer")
        return rows[:MAX_AGENTS]

    async def deliver(self, mail: dict) -> list[str]:
        """Returns the recipients the other PC does not know."""
        data = await self.request("POST", "/api/peer/messages", dict(mail, protocol=PROTOCOL))
        unknown = data.get("unknown")
        if not isinstance(unknown, list):
            raise Busy("unexpected answer")
        return [name for name in mail["to"] if name in unknown]

    async def view(self, name: str) -> dict:
        try:
            data = await self.request("GET", f"/api/peer/agents/{name}/view")
        except NotTrusted as exc:
            raise NoView("untrusted") from exc
        except Unreachable as exc:
            raise NoView("offline") from exc
        except Refused as exc:
            reason = str(exc)
            # Before views existed, there was nothing at this path: not even a reason.
            raise NoView(reason if reason in ("no_access", "no_such_agent")
                         else "outdated" if reason == "HTTP 404" else "failed") from exc
        except Busy as exc:
            raise NoView("failed") from exc
        if data.get("protocol") != PROTOCOL:
            raise NoView("outdated")
        messages, rows = data.get("messages"), data.get("rows")
        if not (isinstance(messages, list) and all(isinstance(m, dict) for m in messages)
                and isinstance(rows, list) and all(isinstance(row, str) for row in rows)
                and isinstance(data.get("status"), str) and isinstance(data.get("activity"), str)):
            raise NoView("failed")
        return dict(supported=bool(data.get("supported")), messages=[clean(m) for m in messages], rows=rows,
                    status=data["status"], activity=data["activity"])


class PeerLink:
    def __init__(self, hub: Hub, *, tick: float = TICK, roster: float = ROSTER,
                 first_delay: float = FIRST_DELAY, max_delay: float = MAX_DELAY,
                 expire: float = EXPIRE, reopen: float = REOPEN, roster_here=None, view_here=None):
        """``roster_here`` returns the names (lower case) in this host's roster;
        ``await view_here(name)`` what there is to see of one, or KeyError."""
        self.hub, self.roster_here, self.view_here = hub, roster_here, view_here
        self.tick, self.roster, self.reopen = tick, roster, reopen
        self.first_delay, self.max_delay, self.expire = first_delay, max_delay, expire
        # Fixed now, like the manager's own files.
        self.files = (peers.config_path(), peers.identity_path())
        self.signature: object = None
        self.config: peers.Config | None = None
        self.clients: dict[str, Client] = {}
        self.runner: web.AppRunner | None = None
        self.next_open = 0.0
        self.tasks: dict[str, asyncio.Task] = {}
        self.failures: dict[str, int] = {}
        self.next_roster: dict[str, float] = {}
        self.connected: set[str] = set()       # PCs whose last answer was a good one.
        self.there: dict[str, set[str]] = {}   # Per PC, the names in its host's roster.
        self.heard: dict[str, set[str]] = {}   # Per PC, who wrote since its list was last asked for.
        # Last problem logged per PC and topic, so that each is logged once.
        self.said: dict[tuple[str, str], str] = {}
        self.next_daily = 0.0

    async def run(self) -> None:
        try:
            while True:
                try:
                    await self.step()
                except Exception as exc:  # Keep going; one bad step must not end peer mail.
                    log(repr(exc))
                await asyncio.sleep(self.tick)
        finally:
            await self.close()

    async def step(self) -> None:
        now = time.monotonic()
        await self.reload()
        if self.config and self.config.peers and self.runner is None and now >= self.next_open:
            await self.open(now)
        if now >= self.next_daily:
            self.next_daily = now + 86400
            self.warn_expiry()
        self.hub.outbox_expire(self.expire)
        for label, client in self.clients.items():
            if label in self.tasks:
                continue
            if now >= self.next_roster.get(label, 0.0) or self.hub.outbox_due(label):
                task = asyncio.get_running_loop().create_task(self.exchange(label, client))
                self.tasks[label] = task
                task.add_done_callback(lambda done, label=label: self.finished(label, done))

    def finished(self, label: str, task: asyncio.Task) -> None:
        if self.tasks.get(label) is task:
            del self.tasks[label]
        if not task.cancelled() and task.exception() is not None:
            log(f"{label}: {task.exception()!r}")

    async def close(self) -> None:
        tasks, self.tasks = list(self.tasks.values()), {}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.close_listener()

    # Configuration ----------------------------------------------------------

    def stamp(self) -> object:
        out = []
        for path in self.files:
            try:
                stat = path.stat()
                # Every save is a new file; "mail" and "full" are of the same size.
                out.append((stat.st_mtime_ns, stat.st_size, stat.st_ino))
            except FileNotFoundError:
                out.append(None)
        return tuple(out)

    async def reload(self) -> None:
        """Take up a pairing change. Nothing else in the host is touched."""
        signature = self.stamp()
        if signature == self.signature:
            return
        broken = False
        try:
            config = peers.load(self.files[0])
            clients = ({label: Client(peer, self.files[1]) for label, peer in config.peers.items()}
                       if config else {})
        except (peers.PeerError, ssl.SSLError, OSError) as exc:
            if isinstance(exc, OSError) and not isinstance(exc, (ssl.SSLError, FileNotFoundError)):
                return  # Being replaced just now: read it on the next step.
            log(f"stopped, the pairing files cannot be used: {exc}")
            config, clients, broken = None, {}, True
        await self.close()
        self.signature, self.config, self.clients = signature, config, clients
        self.failures.clear()
        self.next_roster.clear()
        self.connected.clear()
        self.there = {label: names for label, names in self.there.items() if label in clients}
        self.said.clear()
        self.next_open = self.next_daily = 0.0
        for label in clients:
            self.hub.outbox_wake(label)  # Joining again is how a trust problem gets fixed.
        if not broken:  # Without a peers.json, no PC is paired.
            paired = config.peers if config else {}
            for label in sorted({*self.hub.known_peers(), *self.hub.outbox_summary()}):
                if label not in paired:
                    self.hub.forget_peer(label)

    def warn_expiry(self) -> None:
        if not self.config or not self.config.peers:
            return
        for name, expires in [("this PC", self.config.expires),
                              *((label, peer.expires) for label, peer in self.config.peers.items())]:
            left = peers.days_left(expires)
            if left < peers.RENEW_DAYS:
                log(f"the certificate of {name} " + (f"ends in {int(left)} day(s)" if left > 0 else "has expired")
                    + ": run 'python hub\\cli.py peer pair' on that PC and join its new code on the other one")

    # Listener ---------------------------------------------------------------

    async def open(self, now: float) -> None:
        config = self.config
        app = web.Application(middlewares=[self.guard], client_max_size=1 << 20)
        app.router.add_get("/api/peer/agents", self.get_agents)
        app.router.add_post("/api/peer/messages", self.post_message)
        app.router.add_get("/api/peer/agents/{name}/view", self.get_view)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2.0)
        await runner.setup()
        try:
            tls = peers.tls_context(list(config.peers.values()), server=True, identity=self.files[1])
            await web.TCPSite(runner, config.ip, config.port, ssl_context=tls).start()
        except OSError as exc:  # Includes ssl.SSLError.
            await runner.cleanup()
            self.next_open = now + self.reopen
            self.say("", f"cannot listen on {config.ip}:{config.port} yet ({exc}); trying again")
            return
        self.runner = runner
        self.said.pop(("", ""), None)
        log(f"{config.label} listens on {config.ip}:{config.port} for {', '.join(config.peers)}")

    async def close_listener(self) -> None:
        runner, self.runner = self.runner, None
        if runner is not None:
            await runner.cleanup()

    @web.middleware
    async def guard(self, request: web.Request, handler):
        if "Origin" in request.headers:  # A browser; paired hosts never send one.
            return web.json_response(dict(error="origin_not_allowed"), status=403)
        if self.peer_of(request) is None:
            return web.json_response(dict(error="not_paired"), status=403)
        return await handler(request)

    def peer_of(self, request: web.Request) -> str | None:
        """Who is calling, by the certificate this connection was opened with."""
        return self.label_in(self.config, request)

    @staticmethod
    def label_in(config: peers.Config | None, request: web.Request) -> str | None:
        tls = request.transport.get_extra_info("ssl_object") if request.transport else None
        der = tls.getpeercert(True) if tls is not None else None
        return config.label_of(peers.fingerprint(der)) if der and config else None

    def may_operate(self, request: web.Request) -> bool:
        """Whether the caller has full access at this moment, whatever was read before."""
        try:
            config = peers.load(self.files[0])
        except (peers.PeerError, OSError):
            return False
        label = self.label_in(config, request)
        return label is not None and config.peers[label].access == peers.FULL

    async def get_agents(self, request: web.Request) -> web.Response:
        # Names and programs only: a working folder's path is nobody else's business.
        # The hub also knows agents removed from the roster, and people using the
        # CLI. They can get mail, but the other PC's graph has no use for them.
        here = self.roster_here() if self.roster_here else None
        agents = [dict(name=a["name"], program=a["program"],
                       in_roster=here is None or a["name"].lower() in here)
                  for a in self.hub.agents() if not a["peer"]]
        return web.json_response(dict(node=self.config.label, protocol=PROTOCOL, agents=agents))

    async def post_message(self, request: web.Request) -> web.Response:
        try:
            mail = await request.json()
        except ValueError:
            mail = None
        if not isinstance(mail, dict):
            return web.json_response(dict(error="a JSON object is required"), status=400)
        if mail.get("protocol") != PROTOCOL:
            return web.json_response(dict(error="protocol", protocol=PROTOCOL), status=426)
        peer = self.peer_of(request)
        if peer is None:  # Unpaired, or hung up, while the message was coming in.
            return web.json_response(dict(error="not_paired"), status=403)
        try:
            answer = self.hub.receive(peer, mail)
            if answer["accepted"]:  # Show a new agent at once; the next list asked for has the last word.
                for names in (self.there, self.heard):
                    names.setdefault(peer, set()).add(mail["from"].lower())
            return web.json_response(answer)
        except ValueError as exc:  # HubError, or text that is not valid Unicode.
            return web.json_response(
                dict(error=str(exc) if isinstance(exc, HubError) else "invalid text"), status=400)

    async def get_view(self, request: web.Request) -> web.Response:
        # Not 403: that says the PCs are not paired, and that joining again helps.
        if not self.may_operate(request):
            return web.json_response(dict(error="no_access"), status=409)
        try:
            if self.view_here is None:
                raise KeyError
            view = await self.view_here(request.match_info["name"])
        except KeyError:
            return web.json_response(dict(error="no_such_agent"), status=404)
        if not self.may_operate(request):  # Taken back while the conversation was read.
            return web.json_response(dict(error="no_access"), status=409)
        return web.json_response(dict(fit(view, MAX_VIEW), protocol=PROTOCOL))

    async def view(self, address: str) -> dict:
        """What there is to see of an agent on a paired PC, bob@pc2, or NoView."""
        name, _, label = address.partition("@")
        client = self.clients.get(label.lower())
        if client is None:
            raise NoView("not_paired")
        try:
            name = check_name(name)
        except HubError as exc:
            raise NoView("no_such_agent") from exc
        return await client.view(name)

    def remote_agents(self) -> list[dict]:
        """The agents in the paired PCs' rosters, for the graph. Empty for a PC
        that has not answered since this host started."""
        return [dict(name=a["name"], program=a["program"], peer=a["peer"],
                     connected=a["peer"] in self.connected)
                for a in self.hub.agents()
                if a["peer"] and a["name"].partition("@")[0].lower() in self.there.get(a["peer"], ())]

    # Delivery ---------------------------------------------------------------

    def say(self, label: str, text: str, topic: str = "") -> None:
        if self.said.get((label, topic)) != text:
            self.said[label, topic] = text
            log(f"{label}: {text}" if label else text)

    async def exchange(self, label: str, client: Client) -> None:
        """Fetch the PC's agents when that is due, then deliver what waits for it."""
        now = time.monotonic()
        try:
            if now >= self.next_roster.get(label, 0.0):
                self.next_roster[label] = now + self.roster
                asked = hub_now()
                self.heard.pop(label, None)
                try:
                    agents = await client.agents()
                    self.reachable(label)
                    self.hub.sync_remote(label, agents,
                                         complete_since=asked if len(agents) < MAX_AGENTS else None)
                    self.there[label] = {a["name"].lower() for a in agents
                                         if isinstance(a, dict) and isinstance(a.get("name"), str)
                                         and a.get("in_roster") is not False
                                         } | self.heard.get(label, set())  # Maybe newer than the list.
                except (Busy, Refused, HubError) as exc:  # Mail may still work.
                    self.say(label, f"its list of agents could not be read: {exc}")
            for message_id in self.hub.outbox_due(label):
                await self.deliver(label, client, message_id)
        except Unreachable as exc:
            self.connected.discard(label)
            failures = self.failures.get(label, 0)
            self.failures[label] = failures + 1
            self.hub.outbox_retry(label, str(exc), self.delay(failures))
            self.say(label, str(exc))

    def delay(self, failures: int) -> float:
        """How long to wait after a failure that ``failures`` others came before."""
        return min(self.max_delay, self.first_delay * 2 ** min(failures, 10))

    def reachable(self, label: str) -> None:
        self.connected.add(label)
        if self.failures.pop(label, 0):
            self.said.pop((label, ""), None)
            self.hub.outbox_wake(label)
            log(f"{label}: connected again")

    async def deliver(self, label: str, client: Client, message_id: int) -> None:
        try:
            unknown = await client.deliver(self.hub.outbox_mail(message_id, label, self.config.label))
        except Busy as exc:
            delay = self.delay(self.hub.outbox_attempts(message_id, label))
            self.hub.outbox_retry(label, str(exc), delay, message_id)
            self.say(label, f"it could not take a message: {exc}; trying again", "mail")
        except Refused as exc:
            self.hub.outbox_fail(message_id, label, f"{label} refused it ({exc}).")
        else:
            self.reachable(label)
            self.said.pop((label, "mail"), None)
            self.hub.outbox_done(message_id, label, unknown=unknown)
