"""Mail between paired PCs, and seeing and operating their agents: the listener, and the loop that delivers.

The listener has a port of its own and serves only the paths below, over
mutual TLS (host/peers.py). The cockpit's port never serves them.

    GET  /api/peer/agents              who can be written to here
    POST /api/peer/messages            one message
    GET  /api/peer/mail                who wrote to whom here lately, for the graph
    GET  /api/peer/agents/{name}/view  an agent's conversation and screen
    POST /api/peer/agents/{name}/act   a prompt, an answer or an interrupt for it

The last three are for PCs with full access only ('peer access'): act types into
a terminal, so such a PC can run commands here. peers.json is read for every
such request, so access that is taken back ends with the next one.

An operation carries an id. One that comes again is not done again but gets
the first answer; and nothing here ever sends one again by itself.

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
import re
import ssl
import sys
import time
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

from host import peers
from hub.db import IMPORTANCE, MAX_RECIPIENTS, MAX_SUBJECT, Hub, HubError, check_name, now as hub_now

PROTOCOL = 1
TICK = 1.0
ROSTER = 60.0            # How often each PC's list of agents is fetched.
FIRST_DELAY, MAX_DELAY = 5.0, 300.0
EXPIRE = 7 * 86400.0
REOPEN = 15.0            # The address may not exist yet, e.g. before Tailscale is up.
TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8)
MAX_AGENTS = 500
MAIL_EVERY, MAIL_RETRY = 4.0, 30.0  # Mail for the graph, while a page shows it.
MAIL_AGE = 1800.0        # A line in the graph lasts that long (web/graph.js).
MAX_MAIL = 100
MAX_ANSWER = 1 << 20
MAX_PROMPT = 1 << 16
MAX_REMEMBERED = 1000    # Operations whose answer is kept for when they come again.
OPERATION_ID = re.compile(r"[0-9A-Za-z-]{16,64}\Z")
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# One key at a time: a second one could meet the next question already.
ANSWER = re.compile(r"(?:[0-9yn\r\t ]|\x1b(?:\[[ABCD])?)\Z")
MAX_VIEW = MAX_ANSWER - (1 << 16)  # Leaves room for the rest of the answer.


class Unreachable(Exception):
    """The other PC cannot take mail now; every message for it has to wait."""


class NotTrusted(Unreachable):
    """It will not get better by itself: a person has to pair again or update."""


class Busy(Exception):
    """This one message failed over there; try it again later."""


class Refused(Exception):
    """The other PC will never take this message."""


class NotDone(Exception):
    """Why an operation was not done, as one word for the page: those of NoView but failed, and

    bad_request, not_running
    needs_answer   a question is on the screen, and Enter would answer it
    not_entered    the same, but the text was typed already
    no_question    there is nothing to answer
    changed        the question is not the one that was seen, or something was typed since
    unknown        it may have been done: the answer got lost
    """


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


def operation(data: object) -> dict | None:
    """What an act request asks for, or None if it is not a proper one."""
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not OPERATION_ID.match(data["id"]):
        return None
    kind, text, key = data.get("kind"), data.get("text"), data.get("key")
    if kind == "submit" and isinstance(text, str) and len(text) <= MAX_PROMPT:
        # Without control characters: they are keys to a terminal, not text.
        text = CONTROLS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        return dict(id=data["id"], kind=kind, text=text) if text.strip() else None
    if kind == "answer" and isinstance(key, str) and ANSWER.match(key):
        seen = data.get("seen")  # The mark of the question, from the view.
        return (dict(id=data["id"], kind=kind, key=key, seen=seen)
                if isinstance(seen, str) and 0 < len(seen) <= 64 else None)
    return dict(id=data["id"], kind=kind) if kind == "interrupt" else None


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


def flight(row: object) -> dict | None:
    """One mail among another PC's agents, as the page takes it, or None if it makes no sense."""
    try:
        number, age, subject, to = row["id"], row["age"], row["subject"], row["to"]
        if (type(number) is not int or type(age) not in (int, float) or not 0 <= age <= 2 * MAIL_AGE
                or not isinstance(subject, str) or not isinstance(to, list) or not 0 < len(to) <= MAX_RECIPIENTS):
            return None
        sender, to = check_name(row["from"]), [check_name(name) for name in to]
    except (KeyError, TypeError, HubError):
        return None
    ts = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(timespec="milliseconds")
    return dict(id=number, sender=sender, to=to, ts=ts, subject=CONTROLS.sub("", subject[:MAX_SUBJECT]),
                importance=row.get("importance") if row.get("importance") in IMPORTANCE else "normal")


REFUSALS = frozenset({"no_access", "no_such_agent", "bad_request", "not_running", "needs_answer", "not_entered",
                      "no_question", "changed", "outdated"})
NOT_CONNECTED = (aiohttp.ClientConnectorError,
                 *filter(None, [getattr(aiohttp, "ConnectionTimeoutError", None)]))  # Since aiohttp 3.10.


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

    async def mail(self) -> list[dict]:
        """The latest mail among the agents there; Refused without full access or before 1.8.0."""
        data = await self.request("GET", "/api/peer/mail")
        if data.get("protocol") != PROTOCOL or not isinstance(data.get("mail"), list):
            raise Busy("unexpected answer")
        return [mail for mail in map(flight, data["mail"][-MAX_MAIL:]) if mail]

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
                    status=data["status"], activity=data["activity"],
                    # 1.6.0 has no marks: it can be viewed but not operated.
                    operable=isinstance(data.get("seen"), str),
                    **{name: value if isinstance(value := data.get(name), str) else "" for name in ("question", "seen")})


    async def act(self, name: str, operation: dict) -> None:
        try:
            await self.request("POST", f"/api/peer/agents/{name}/act", dict(operation, protocol=PROTOCOL))
        except Unreachable as exc:
            cause = exc.__cause__
            if isinstance(exc, NotTrusted) and (cause is None or tls_problem(cause)):
                raise NotDone("untrusted") from exc
            # Only if it never got connected is it certain that nothing was done there.
            raise NotDone("offline" if isinstance(cause, NOT_CONNECTED) else "unknown") from exc
        except Refused as exc:
            reason = str(exc)
            raise NotDone(reason if reason in REFUSALS
                          else "outdated" if reason == "HTTP 404" else "unknown") from exc
        except Busy as exc:
            raise NotDone("unknown") from exc


class PeerLink:
    def __init__(self, hub: Hub, *, tick: float = TICK, roster: float = ROSTER,
                 first_delay: float = FIRST_DELAY, max_delay: float = MAX_DELAY,
                 expire: float = EXPIRE, reopen: float = REOPEN, roster_here=None, view_here=None, act_here=None):
        """``roster_here`` returns the names (lower case) in this host's roster;
        ``await view_here(name)`` what there is to see of one, and
        ``await act_here(label, operation)`` why what the PC ``label`` asked for was
        not done, or None. These two raise KeyError for one that is not in the roster."""
        self.hub, self.roster_here, self.view_here, self.act_here = hub, roster_here, view_here, act_here
        # What each PC (its label) asked for, by the operation's id, and the task that does it.
        self.operations: dict[tuple[str, str], tuple[dict, asyncio.Task]] = {}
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
        self.mail: dict[str, list[dict]] = {}  # Per PC, the latest mail among its agents. Never stored.
        self.mail_tasks: dict[str, asyncio.Task] = {}
        self.next_mail: dict[str, float] = {}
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
        tasks = [*self.tasks.values(), *self.mail_tasks.values()]
        self.tasks, self.mail_tasks = {}, {}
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
        self.mail.clear()
        self.next_mail.clear()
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
        app.router.add_get("/api/peer/mail", self.get_mail)
        app.router.add_get("/api/peer/agents/{name}/view", self.get_view)
        app.router.add_post("/api/peer/agents/{name}/act", self.post_act)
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

    def operator(self, request: web.Request) -> str | None:
        """Who is calling, if it has full access at this moment, whatever was read before."""
        try:
            config = peers.load(self.files[0])
        except (peers.PeerError, OSError):
            return None
        label = self.label_in(config, request)  # None as well if the caller has hung up.
        return label if label is not None and config.peers[label].access == peers.FULL else None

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

    async def get_mail(self, request: web.Request) -> web.Response:
        label = self.operator(request)
        if label is None:
            return web.json_response(dict(error="no_access"), status=409)
        here = self.roster_here() if self.roster_here else None
        rows = []
        for mail in self.hub.mail_among_us(label, MAIL_AGE, MAX_MAIL):
            to = [name for name in mail["to"] if here is None or name.lower() in here]
            if to and (here is None or mail["from"].lower() in here):
                rows.append(dict(mail, to=to))
        return web.json_response(dict(mail=rows, protocol=PROTOCOL))

    async def get_view(self, request: web.Request) -> web.Response:
        # Not 403: that says the PCs are not paired, and that joining again helps.
        if self.operator(request) is None:
            return web.json_response(dict(error="no_access"), status=409)
        try:
            if self.view_here is None:
                raise KeyError
            view = await self.view_here(request.match_info["name"])
        except KeyError:
            return web.json_response(dict(error="no_such_agent"), status=404)
        if self.operator(request) is None:  # Taken back while the conversation was read.
            return web.json_response(dict(error="no_access"), status=409)
        return web.json_response(dict(fit(view, MAX_VIEW), protocol=PROTOCOL))

    async def post_act(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            data = None
        label, name = self.operator(request), request.match_info["name"].lower()
        if label is None:
            return web.json_response(dict(error="no_access"), status=409)
        if isinstance(data, dict) and data.get("protocol") != PROTOCOL:
            return web.json_response(dict(error="outdated"), status=409)
        asked = operation(data)
        if asked is None:
            return web.json_response(dict(error="bad_request"), status=400)
        asked, key = dict(asked, name=name), (label, asked["id"])
        if key not in self.operations:
            for old in [k for k, (_, task) in self.operations.items() if task.done()][:-MAX_REMEMBERED]:
                del self.operations[old]
            # A task of its own: once begun it is finished, even if the caller hangs up.
            self.operations[key] = asked, asyncio.get_running_loop().create_task(self.do(label, asked))
        known, task = self.operations[key]
        if known != asked:  # The id of something else.
            return web.json_response(dict(error="bad_request"), status=400)
        problem = await asyncio.shield(task)
        if problem:
            return web.json_response(dict(error=problem), status=409)
        return web.json_response(dict(ok=True, protocol=PROTOCOL))

    async def do(self, label: str, asked: dict) -> str | None:
        try:
            if self.act_here is None:
                raise KeyError
            return await self.act_here(label, asked)
        except KeyError:
            return "no_such_agent"
        except Exception as exc:
            log(f"{label}: {asked['kind']} for {asked['name']}: {exc!r}")
            return "unknown"  # Maybe half done.

    def there_at(self, address: str, problem: type[Exception]) -> tuple[Client, str]:
        """The PC of bob@pc2, and the name there."""
        name, _, label = address.partition("@")
        client = self.clients.get(label.lower())
        if client is None:
            raise problem("not_paired")
        try:
            return client, check_name(name)
        except HubError as exc:
            raise problem("no_such_agent") from exc

    async def view(self, address: str) -> dict:
        """What there is to see of an agent on a paired PC, bob@pc2, or NoView."""
        client, name = self.there_at(address, NoView)
        return await client.view(name)

    async def act(self, address: str, data: dict) -> None:
        """Have a paired PC do something to its agent bob@pc2, or NotDone."""
        client, name = self.there_at(address, NotDone)
        asked = operation(data)
        if asked is None:
            raise NotDone("bad_request")
        await client.act(name, asked)

    def remote_mail(self) -> dict[str, list[dict]]:
        """Per paired PC, the latest mail among its own agents, as far as it lets this PC see it.

        For the graph: what was fetched last, at once. Asking is also what gets
        it fetched anew, so with no page open nothing is.
        """
        now = time.monotonic()
        for label, client in self.clients.items():
            if label in self.connected and label not in self.mail_tasks and now >= self.next_mail.get(label, 0.0):
                self.mail_tasks[label] = asyncio.get_running_loop().create_task(self.fetch_mail(label, client))
        return {label: [dict(id=m["id"], sender=f"{m['sender']}@{label}", ts=m["ts"], subject=m["subject"],
                             recipients=", ".join(f"{name}@{label}" for name in m["to"]), importance=m["importance"])
                        for m in mails] for label, mails in self.mail.items()}

    async def fetch_mail(self, label: str, client: Client) -> None:
        wait = MAIL_RETRY
        try:
            self.mail[label] = await client.mail()
            wait = MAIL_EVERY
        except (Refused, NotTrusted):  # No longer ours to see, or never was.
            self.mail.pop(label, None)
        except (Unreachable, Busy):
            pass
        finally:
            if self.mail_tasks.get(label) is asyncio.current_task():  # Else the pairing changed.
                del self.mail_tasks[label]
                self.next_mail[label] = time.monotonic() + wait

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
