"""The Windows host: agent terminals over WebSocket plus a small JSON API.

    python host/server.py [--port 8791] [--open]

start.cmd runs this with --open. If a host is already listening on
the port, a second start only opens the page.

Listens on 127.0.0.1 only. A web page from another site must not be able to
type into an agent's terminal, so every request must carry this host as its
Host header (no DNS rebinding), any Origin must be this host's own page,
and state-changing requests must carry the custom ``X-Orrery`` header,
which a cross-site form or simple request cannot send.

Mail from paired PCs does not come in here: it has a listener of its own
(host/peer_link.py), opened only once a PC is paired.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from aiohttp import WSMsgType, web

WINDOWS = Path(__file__).resolve().parent.parent
# Files borrowed from ORRERY, at their paths there (tools/sync_upstream.py).
REPO = WINDOWS / "third_party" / "orrery"
sys.path.insert(0, str(WINDOWS))
from hub.db import HubError  # noqa: E402
from host import __version__, adapters, folders, operations, portraits, programs  # noqa: E402
from host.dispatcher import Dispatcher  # noqa: E402
from host.peer_link import NotDone, NoView, PeerLink  # noqa: E402
from host.sessions import Manager  # noqa: E402

WEB = WINDOWS / "web"
VENDOR = REPO / "bridge" / "vendor"
ICONS = REPO / "bridge" / "assets"
PORTRAITS = portraits.PORTRAITS  # Licenses per image: CREDITS.md.
MODELS_EVERY = 3600.0  # Seconds until the CLIs are asked for their models again,
MODELS_RETRY = 600.0   # or until one that could not tell is.
VIEW_MESSAGES = 120    # Of a conversation, for a paired PC.
MANAGER = web.AppKey("manager", Manager)
SETTINGS = web.AppKey("settings", dict)
TOKEN_COOKIE = "orrery_token"
TOKEN_MAX_AGE = 30 * 24 * 60 * 60
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})
AUTH_REQUIRED_HTML = (
    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<title>ORRERY · Sign-in required</title>"
    "<style>body{background:#0b0d11;color:#ece5d6;font-family:system-ui,sans-serif;"
    "display:grid;place-items:center;min-height:100dvh;margin:0;padding:24px}"
    "main{max-width:460px;background:#111419;border:1px solid rgba(236,229,214,.12);"
    "border-radius:10px;padding:20px 22px;line-height:1.7}"
    "h1{margin:0 0 10px;font-size:18px;color:#f2b65a}"
    "code{background:#161a21;padding:2px 6px;border-radius:4px}</style></head>"
    "<body><main><h1>Sign-in required</h1>"
    "<p>Open the URL with <code>?token=...</code> that the host printed when it started on the PC. "
    "It is then kept in a cookie, and the plain URL works from the next time.</p></main></body></html>"
)


def load_or_create_token(*, rotate: bool = False, path: Path | None = None) -> str:
    """Persist the remote access token under state_dir so restarts do not lock out mobile clients."""
    token_path = path or (programs.state_dir() / "remote_token")
    if not rotate and token_path.is_file():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(token + "\n", encoding="utf-8")
    return token


def _expand_allowed_host(raw: str, default_port: int) -> tuple[set[str], set[str]]:
    """Turn one --allow-host entry into allowed Host values and Origin values."""
    text = raw.strip()
    if not text:
        return set(), set()
    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        netloc = parsed.netloc
    else:
        netloc = text.split("/", 1)[0]
    netloc = netloc.strip().rstrip(".").lower()
    if not netloc:
        return set(), set()
    # Strip trailing dot from hostname before any :port (e.g. Tailscale DNSName).
    parsed = urllib.parse.urlsplit(f"//{netloc}")
    hostname = (parsed.hostname or "").rstrip(".")
    if not hostname:
        return set(), set()
    if ":" in hostname and not hostname.startswith("["):
        host_part = f"[{hostname}]"
    else:
        host_part = hostname
    try:
        explicit_port = parsed.port
    except ValueError:
        return set(), set()
    if explicit_port is not None:
        h = f"{host_part}:{explicit_port}"
        return {h}, {f"http://{h}", f"https://{h}"}
    hosts = {host_part, f"{host_part}:443", f"{host_part}:{default_port}"}
    origins = {
        f"http://{host_part}",
        f"https://{host_part}",
        f"http://{host_part}:{default_port}",
        f"https://{host_part}:{default_port}",
    }
    return hosts, origins


def allowed(app) -> tuple[set[str], set[str]]:
    port = app[SETTINGS]["port"]
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}
    for entry in app[SETTINGS].get("allow_hosts", ()):
        extra_hosts, extra_origins = _expand_allowed_host(entry, port)
        hosts |= extra_hosts
        origins |= extra_origins
    return hosts, origins


def tailscale_info(runner=None) -> tuple[str | None, str | None]:
    """Return (dns_name, ipv4) of this machine on Tailscale, or raise RuntimeError."""
    if runner is None:
        def runner():
            return subprocess.run(
                ["tailscale", "status", "--json"],
                capture_output=True, text=True, timeout=5, check=False,
            )
    try:
        result = runner()
    except FileNotFoundError as exc:
        raise RuntimeError("tailscale command was not found in PATH.") from exc
    except Exception as exc:
        raise RuntimeError(f"failed to run tailscale status: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"tailscale status failed: {detail or result.returncode}")
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError("tailscale status returned invalid JSON.") from exc
    self_node = data.get("Self") or {}
    dns_name = str(self_node.get("DNSName") or "").strip().rstrip(".") or None
    ipv4 = None
    for raw_ip in self_node.get("TailscaleIPs") or ():
        try:
            addr = ipaddress.ip_address(str(raw_ip).strip())
        except ValueError:
            continue
        if addr.version == 4:
            ipv4 = str(addr)
            break
    if not dns_name and not ipv4:
        raise RuntimeError("Tailscale is not logged in or has no IP/DNS name.")
    return dns_name, ipv4


@dataclass
class NetworkPlan:
    binds: list[str]
    allow_hosts: list[str]
    remote_enabled: bool
    ts_dns: str | None = None
    ts_ip: str | None = None
    warning: str | None = None


def plan_network(bind_host: str, allow_hosts: list[str] | tuple[str, ...], tailscale: bool, *,
                 tailscale_fn=tailscale_info) -> NetworkPlan:
    """Build bind addresses and allowed hosts. 127.0.0.1 is always kept."""
    host = (bind_host or "127.0.0.1").strip()
    if host.lower() in WILDCARD_HOSTS:
        raise ValueError(
            f"Binding to {host!r} is not allowed (it exposes the host to LAN/public networks). "
            "Use --tailscale or specify a concrete interface IP."
        )
    binds = ["127.0.0.1"]
    allow = [h for h in allow_hosts if h and h.strip()]

    def add_bind(addr: str) -> None:
        if addr and addr not in binds:
            binds.append(addr)

    def add_allow(entry: str) -> None:
        if entry and entry not in allow:
            allow.append(entry)

    if host.lower() not in ("", "127.0.0.1", "localhost"):
        add_bind(host)
        add_allow(host)

    ts_dns: str | None = None
    ts_ip: str | None = None
    warning: str | None = None
    if tailscale:
        try:
            ts_dns, ts_ip = tailscale_fn()
        except RuntimeError as exc:
            warning = f"Tailscale unavailable ({exc}); continuing on 127.0.0.1 only."
        else:
            if ts_dns:
                add_allow(ts_dns)
            if ts_ip:
                add_allow(ts_ip)
                add_bind(ts_ip)

    remote_enabled = bool(allow) or len(binds) > 1
    return NetworkPlan(
        binds=binds,
        allow_hosts=allow,
        remote_enabled=remote_enabled,
        ts_dns=ts_dns,
        ts_ip=ts_ip,
        warning=warning,
    )


def _is_local_request(request: web.Request) -> bool:
    port = request.app[SETTINGS]["port"]
    if request.host.lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
        return False
    if request.remote not in ("127.0.0.1", "::1"):
        return False
    if "X-Forwarded-For" in request.headers or "Tailscale-User-Login" in request.headers:
        return False
    return True


def _token_matches(candidate: str | None, expected: str) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate, expected)


@web.middleware
async def guard(request: web.Request, handler):
    if "Tailscale-Funnel-Request" in request.headers:
        return web.json_response(dict(error="funnel_not_allowed"), status=403)
    hosts, origins = allowed(request.app)
    if request.host.lower() not in hosts:
        return web.json_response(dict(error="host_not_allowed"), status=403)
    origin = request.headers.get("Origin")
    if origin is not None and origin.lower() not in origins:
        return web.json_response(dict(error="origin_not_allowed"), status=403)
    auth_token = request.app[SETTINGS].get("auth_token")
    if auth_token:
        header_token = request.headers.get("X-Orrery-Token")
        cookie_token = request.cookies.get(TOKEN_COOKIE)
        if not (_token_matches(header_token, auth_token) or _token_matches(cookie_token, auth_token)):
            query_token = request.query.get("token")
            if request.method == "GET" and request.path in ("/", "/mobile") and _token_matches(query_token, auth_token):
                rest = [(k, v) for k, v in request.query.items() if k != "token"]
                target = request.path + ("?" + urllib.parse.urlencode(rest) if rest else "")
                resp = web.Response(status=302, headers={"Location": target, "Cache-Control": "no-store"})
                is_https = (request.scheme == "https"
                            or request.headers.get("X-Forwarded-Proto", "").lower() == "https")
                resp.set_cookie(TOKEN_COOKIE, auth_token, httponly=True, samesite="Lax",
                                path="/", max_age=TOKEN_MAX_AGE, secure=is_https)
                return resp
            if request.method == "GET" and request.path in ("/", "/mobile"):
                return web.Response(text=AUTH_REQUIRED_HTML, content_type="text/html", status=403)
            return web.json_response(dict(error="auth_required"), status=403)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("X-Orrery") != "1":
        return web.json_response(dict(error="missing_x_orrery_header"), status=403)
    response = await handler(request)
    if isinstance(response, web.StreamResponse) and not isinstance(response, web.WebSocketResponse):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def error(message: str, status: int = 400) -> web.Response:
    return web.json_response(dict(error=message), status=status)


async def body(request: web.Request) -> dict:
    try:
        value = await request.json()
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


async def index(request):
    return web.FileResponse(WEB / "index.html")


async def mobile_index(request):
    return web.FileResponse(WEB / "mobile.html")


async def state(request):
    app = request.app
    config = app[SETTINGS]["link"].config
    agents = [dict(a, portrait=portraits.portrait_stem(a["name"])) for a in app[MANAGER].snapshot()]
    adapter_meta = [adapter.to_metadata() for adapter in adapters.all_adapters()]
    opencode_meta = next((m for m in adapter_meta if m["id"] == "opencode"), None)
    return web.json_response(dict(
        version=__version__,
        agents=agents,
        node=config.label if config else None,  # What paired PCs call this one.
        # Apart from ``agents``: they have no terminal here, and nothing here can start or stop them.
        remote_agents=[dict(a, portrait=portraits.portrait_stem(a["name"].partition("@")[0]))
                       for a in app[SETTINGS]["link"].remote_agents()],
        agy_hub=app[SETTINGS].get("agy_hub"),
        adapters=adapter_meta,
        programs={m["id"]: m["available"] for m in adapter_meta},
        opencode_models=[m["id"] for m in opencode_meta["models"]] if opencode_meta else [],
        # xterm.js leaves reflow to ConPTY when it knows the Windows build.
        windows_build=sys.getwindowsversion().build if sys.platform == "win32" else None,
        hub_db=str(app[MANAGER].hub.path)))


def unused_name(manager) -> str:
    """A scientist's name for an agent created without one.

    Names the hub already knows are skipped too: a removed agent's mail
    stays in hub.db, and a newcomer must not inherit it.
    """
    taken = set(manager.agents) | {a["name"] for a in manager.hub.agents()}
    return portraits.random_name(taken)


async def create_agent(request):
    data = await body(request)
    manager = request.app[MANAGER]
    name = str(data.get("name") or "").strip() or unused_name(manager)
    raw_model = data.get("model")
    try:
        # With start (the default) the agent joins the roster only once its
        # terminal is up; a failed start leaves nothing behind.
        agent = manager.create(name, str(data.get("program", "")), str(data.get("cwd", "")),
                               start=bool(data.get("start", True)), resume=bool(data.get("resume")),
                               rows=int(data.get("rows") or 30), cols=int(data.get("cols") or 120),
                               extra_args=data.get("extra_args"),
                               model=raw_model if isinstance(raw_model, str) else None,
                               effort=data.get("effort"))
    except (HubError, FileNotFoundError, ValueError) as exc:
        return error(str(exc))
    except OSError as exc:
        return error(f"could not start: {exc}", 500)
    return web.json_response(dict(ok=True, name=agent.name))


async def update_agent(request):
    """Update an agent's per-agent extra_args (takes effect on the next start)."""
    data = await body(request)
    if "extra_args" not in data:
        return error("extra_args is required")
    manager = request.app[MANAGER]
    try:
        agent = manager.update_extra_args(request.match_info["name"], data.get("extra_args"))
    except KeyError:
        return error("no such agent", 404)
    except HubError as exc:
        return error(str(exc))
    session = manager.sessions.get(agent.name.lower())
    running = session is not None and session.status == "running"
    return web.json_response(dict(ok=True, name=agent.name, extra_args=agent.extra_args,
                                  restart_required=running))


async def reorder_agents(request):
    """Persist the user's custom roster order."""
    data = await body(request)
    if "names" not in data:
        return error("names is required")
    try:
        order = request.app[MANAGER].reorder(data.get("names"))
    except HubError as exc:
        return error(str(exc))
    return web.json_response(dict(ok=True, order=order))


async def pick_folder(request):
    """Open Windows' folder dialog on this desktop; answer with the chosen path or null."""
    if not _is_local_request(request):
        return error("The folder dialog opens only on the PC itself. Type the path of a folder on that PC.", 409)
    settings = request.app[SETTINGS]
    if settings["picking"]:
        return error("a folder dialog is already open", 409)
    data = await body(request)
    initial = str(data.get("initial") or "")
    settings["picking"] = True
    try:
        path = await asyncio.get_running_loop().run_in_executor(None, settings["picker"], initial)
    except Exception as exc:  # Tk missing or the dialog failing must not take the host down.
        return error(f"could not open the folder dialog: {exc}", 500)
    finally:
        settings["picking"] = False
    return web.json_response(dict(ok=True, path=path))


async def start_agent(request):
    data = await body(request)
    try:
        request.app[MANAGER].start(request.match_info["name"], resume=bool(data.get("resume")),
                                   rows=int(data.get("rows") or 30), cols=int(data.get("cols") or 120))
    except KeyError:
        return error("no such agent", 404)
    except (FileNotFoundError, ValueError) as exc:
        return error(str(exc))
    except OSError as exc:
        return error(f"could not start: {exc}", 500)
    return web.json_response(dict(ok=True))


async def stop_agent(request):
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, request.app[MANAGER].stop, request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    return web.json_response(dict(ok=True))


async def remove_agent(request):
    manager = request.app[MANAGER]
    try:
        # Terminating blocks briefly; the roster itself changes on the loop.
        await asyncio.get_running_loop().run_in_executor(None, manager.stop, request.match_info["name"])
        manager.remove(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    return web.json_response(dict(ok=True))


async def screen(request):
    """The host's rendering of an agent's screen as plain text rows."""
    try:
        session = request.app[MANAGER].session(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    return web.json_response(dict(rows=session.screen_rows(), size=[session.rows, session.cols],
                                  activity=session.activity, hook=session.hook_state))


async def conversation(agent, limit: int) -> dict:
    """Structured conversation history from the agent's transcript."""
    adapter = adapters.find_adapter(agent.program)
    if adapter is None or not adapter.supports_history:
        return dict(supported=False, messages=[])
    if not agent.conversation:
        return dict(supported=True, messages=[])
    transcript = adapter.transcript_path(agent.conversation)
    if transcript is None:
        return dict(supported=True, messages=[])
    loop = asyncio.get_running_loop()
    messages = await loop.run_in_executor(
        None, lambda: adapter.read_history(agent.conversation, limit=limit, path=transcript)
    )
    return dict(supported=True, messages=messages)


async def history(request):
    try:
        agent = request.app[MANAGER].get(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    try:
        limit = int(request.query.get("limit", "80"))
    except ValueError:
        return error("limit must be an integer")
    return web.json_response(await conversation(agent, limit))


async def view_for_peer(manager, name: str) -> dict:
    """What a paired PC with full access sees of an agent; KeyError if it is not in the roster."""
    agent = manager.get(name)
    talk = await conversation(agent, VIEW_MESSAGES)
    if manager.get(name) is not agent:  # Another one has taken the name meanwhile.
        raise KeyError(name)
    # Not manager.session(), which makes one: looking must not change anything here.
    session = manager.sessions.get(agent.name.lower())
    if session is None:
        return dict(talk, rows=[], status="stopped", activity="stopped", question="", seen="")
    question, seen = session.question()
    return dict(talk, rows=session.screen_rows(), status=session.status, activity=session.activity,
                question=question, seen=seen)


async def remote_view(request):
    """The conversation and screen of an agent on a paired PC; nothing of it is kept here."""
    try:
        return web.json_response(await request.app[SETTINGS]["link"].view(request.match_info["name"]))
    except NoView as exc:
        return error(str(exc), 502)


async def act_for_peer(manager, log: Path, peer: str, operation: dict) -> str | None:
    """Do what a paired PC with full access asks, and record it; returns why it was not done, or None.
    KeyError if the agent is not in the roster."""
    session = manager.sessions.get(manager.get(operation["name"]).name.lower())
    question, result = "", "unknown"
    try:
        problem, question = await act_on(session, operation)
        result = problem or "done"
        return problem
    finally:
        operations.record(log, peer, operation, question, result)


async def act_on(session, operation: dict) -> tuple[str | None, str]:
    """Why it was not done, or None, and the question it met, for the record."""
    if session is None or session.status != "running":
        return "not_running", ""
    if operation["kind"] == "submit":
        return await session.submit(session.owner, operation["text"], careful=True), ""
    if operation["kind"] == "answer":
        return await session.answer(operation["key"], operation["seen"])
    question = session.question()[0]
    await session.interrupt(session.owner)
    return None, question


async def remote_act(request):
    """A prompt, an answer or an interrupt for an agent on a paired PC."""
    try:
        await request.app[SETTINGS]["link"].act(request.match_info["name"], await body(request))
    except NotDone as exc:
        return error(str(exc), 502)
    return web.json_response(dict(ok=True))


async def submit_prompt(request):
    """Submit a prompt to a running agent over HTTP (used by mobile UI)."""
    try:
        session = request.app[MANAGER].session(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    if session.status != "running":
        return error("agent is not running", 409)
    data = await body(request)
    text = str(data.get("text") or "")
    if not text.strip():
        return error("text is required")
    # Preserve the existing terminal owner so PC browser arrow keys / terminal
    # query responses are not dropped after a mobile HTTP submit.
    await session.submit(session.owner, text)
    return web.json_response(dict(ok=True))


async def send_input(request):
    """Send a short control/key sequence to a running agent (e.g. Esc, 1\\r, \\r)."""
    try:
        session = request.app[MANAGER].session(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    if session.status != "running":
        return error("agent is not running", 409)
    data = await body(request)
    raw = str(data.get("data") or "")
    if not raw or len(raw) > 64:
        return error("invalid input")
    session.write(raw)
    return web.json_response(dict(ok=True))


async def interrupt_agent(request):
    """Stop the current turn over HTTP (used by mobile UI; handles OpenCode double-Esc)."""
    try:
        session = request.app[MANAGER].session(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    if session.status != "running":
        return error("agent is not running", 409)
    await session.interrupt(session.owner)
    return web.json_response(dict(ok=True))


async def hook(request):
    """Claude hooks (host/hook.py): SessionStart, UserPromptSubmit, Stop."""
    data = await body(request)
    manager = request.app[MANAGER]
    session = manager.sessions.get(str(data.get("agent", "")).lower())
    if session is None:
        return error("no such session", 404)
    session.hook(str(data.get("event", "")))
    manager.conversation_seen(session.name, str(data.get("session_id") or ""))
    return web.json_response(dict(ok=True, activity=session.activity))


async def mail_recent(request):
    try:
        limit = int(request.query.get("limit", "50"))
    except ValueError:
        return error("limit must be an integer")
    return web.json_response(dict(messages=request.app[MANAGER].hub.recent(limit=limit)))


async def remote_mail(request):
    return web.json_response(dict(mail=request.app[SETTINGS]["link"].remote_mail()))


async def register_agy(request):
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, programs.register_agy_hub)
    except (FileNotFoundError, RuntimeError, OSError) as exc:
        return error(str(exc), 500)
    request.app[SETTINGS]["agy_hub"] = await loop.run_in_executor(None, programs.agy_hub_registered)
    return web.json_response(dict(ok=True, agy_hub=request.app[SETTINGS]["agy_hub"]))


async def terminal(request):
    """Replay, then live output; input and resize come back as JSON messages."""
    try:
        session = request.app[MANAGER].session(request.match_info["name"])
    except KeyError:
        return error("no such agent", 404)
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
    await ws.prepare(request)
    queue: asyncio.Queue = asyncio.Queue()
    session.viewers.add(queue)

    async def pump():
        replay = session.replay()
        await ws.send_json(dict(type="hello", status=session.status, exit_code=session.exit_code,
                                rows=session.rows, cols=session.cols, replay=bool(replay)))
        if replay:
            await ws.send_json(dict(type="output", data=replay))
        while True:
            events = [await queue.get()]
            while not queue.empty():
                events.append(queue.get_nowait())
            pending: list[str] = []  # Consecutive output becomes one frame.
            for kind, value in events + [("flush", None)]:
                if kind == "output":
                    pending.append(value)
                    continue
                if pending:
                    await ws.send_json(dict(type="output", data="".join(pending)))
                    pending = []
                if kind == "reset":
                    await ws.send_json(dict(type="reset"))
                elif kind == "exit":
                    await ws.send_json(dict(type="exit", exit_code=value))

    sender = asyncio.create_task(pump())
    submits: set[asyncio.Task] = set()
    try:
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(message.data)
            except ValueError:
                continue
            if data.get("type") == "input" and isinstance(data.get("data"), str):
                session.viewer_input(queue, data["data"])
            elif data.get("type") == "interrupt":
                submits.add(asyncio.create_task(session.interrupt(queue)))
                for done in [task for task in submits if task.done()]:
                    submits.discard(done)
            elif data.get("type") == "submit" and isinstance(data.get("text"), str):
                submits.add(asyncio.create_task(session.submit(queue, data["text"][:65536])))
                for done in [task for task in submits if task.done()]:
                    submits.discard(done)
            elif data.get("type") == "resize":
                try:
                    session.viewer_resize(queue, int(data.get("rows")), int(data.get("cols")))
                except (TypeError, ValueError):
                    pass
    finally:
        session.viewers.discard(queue)
        if session.owner is queue:
            session.owner = None
        sender.cancel()
    return ws


async def fetch_models() -> None:
    """Keep the model suggestions current: vendors add and retire models while the host runs."""
    loop = asyncio.get_running_loop()
    while True:
        failed = False  # Offline or signed out, say; the suggestions so far stay.
        for adapter in adapters.all_adapters():
            try:
                if adapter.find_executable() and not await loop.run_in_executor(None, adapter.refresh_models):
                    failed = True
            except Exception as exc:  # One bad answer must not stop the next round.
                print(f"models of {adapter.id}: {exc!r}", file=sys.stderr, flush=True)
                failed = True
        await asyncio.sleep(MODELS_RETRY if failed else MODELS_EVERY)


async def on_startup(app):
    loop = asyncio.get_running_loop()
    settings = app[SETTINGS]
    app[MANAGER] = Manager(loop, hub_db=settings.get("hub_db"),
                           host_url=f"http://127.0.0.1:{settings['port']}",
                           host_token=settings.get("auth_token"),
                           builder=settings.get("builder"))
    dispatcher = Dispatcher(app[MANAGER], **settings.get("dispatcher", {}))
    settings["dispatcher_task"] = loop.create_task(dispatcher.run())
    manager = app[MANAGER]
    log = operations.log_path()  # Fixed now, like the manager's own files.
    link = PeerLink(manager.hub, roster_here=lambda: set(manager.agents),
                    view_here=lambda name: view_for_peer(manager, name),
                    act_here=lambda peer, operation: act_for_peer(manager, log, peer, operation), **settings.get("peer_link", {}))
    settings["link"] = link
    settings["peer_task"] = loop.create_task(link.run())
    settings["tracker_task"] = loop.create_task(track_conversations(app[MANAGER]))
    if settings.get("check_agy", True):
        settings["models_task"] = loop.create_task(fetch_models())
        settings["agy_hub"] = await loop.run_in_executor(None, programs.agy_hub_registered)


async def track_conversations(manager, interval: float = 3.0):
    """Keep each agent's conversation id and model current."""
    loop = asyncio.get_running_loop()
    while True:
        for scan in (manager.track_conversations, manager.track_models):
            try:
                await loop.run_in_executor(None, scan)
            except Exception as exc:  # A bad scan must not stop the next one.
                print(f"conversation tracker: {exc!r}", file=sys.stderr, flush=True)
        await asyncio.sleep(interval)


async def on_shutdown(app):
    names = ("dispatcher_task", "tracker_task", "peer_task", "models_task")
    # Some are missing when startup failed halfway.
    tasks = [task for task in map(app[SETTINGS].get, names) if task is not None]
    for task in tasks:
        task.cancel()
    # The peer listener must be closed, and hub.db left alone, before the hub goes.
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.get_running_loop().run_in_executor(None, app[MANAGER].stop_all)


async def on_cleanup(app):
    app[MANAGER].hub.close()


async def favicon(request):
    return web.FileResponse(REPO / "bridge" / "orbit.svg")


def make_app(port: int, hub_db: str | None = None, *, builder=None,
             check_agy: bool = True, dispatcher: dict | None = None,
             picker=None, allow_hosts: list[str] | tuple[str, ...] | None = None,
             auth_token: str | None = None, peer_link: dict | None = None) -> web.Application:
    """``picker`` stands in for the folder dialog in tests: (initial) -> path or None."""
    app = web.Application(middlewares=[guard], client_max_size=1 << 20)
    app[SETTINGS] = dict(port=port, hub_db=hub_db, builder=builder, check_agy=check_agy,
                         dispatcher=dispatcher or {}, picker=picker or folders.pick_folder,
                         picking=False, allow_hosts=list(allow_hosts or ()),
                         auth_token=auth_token, peer_link=peer_link or {})
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/mobile", mobile_index)
    app.router.add_get("/favicon.svg", favicon)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/agents", create_agent)
    app.router.add_post("/api/agents/reorder", reorder_agents)
    app.router.add_patch("/api/agents/{name}", update_agent)
    app.router.add_post("/api/pick-folder", pick_folder)
    app.router.add_post("/api/agents/{name}/start", start_agent)
    app.router.add_post("/api/agents/{name}/stop", stop_agent)
    app.router.add_delete("/api/agents/{name}", remove_agent)
    app.router.add_get("/api/agents/{name}/screen", screen)
    app.router.add_get("/api/agents/{name}/history", history)
    app.router.add_get("/api/remote/{name}/view", remote_view)
    app.router.add_post("/api/remote/{name}/act", remote_act)
    app.router.add_post("/api/agents/{name}/submit", submit_prompt)
    app.router.add_post("/api/agents/{name}/input", send_input)
    app.router.add_post("/api/agents/{name}/interrupt", interrupt_agent)
    app.router.add_post("/api/hook", hook)
    app.router.add_get("/api/mail/recent", mail_recent)
    app.router.add_get("/api/remote-mail", remote_mail)
    app.router.add_post("/api/agy/register-hub", register_agy)
    app.router.add_get("/ws/{name}", terminal)
    app.router.add_static("/web/", WEB)
    app.router.add_static("/vendor/", VENDOR)
    app.router.add_static("/icons/", ICONS)
    app.router.add_static("/portraits/", PORTRAITS)
    return app


def probe(port: int) -> str:
    """What answers on the port: "free", "orrery" (a host already running) or "other"."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
    except OSError:
        return "free"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/state", timeout=3) as response:
            data = json.load(response)
        return "orrery" if isinstance(data, dict) and "agents" in data and "hub_db" in data else "other"
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            try:
                data = json.loads(exc.read().decode("utf-8", "replace"))
            except ValueError:
                return "other"
            if isinstance(data, dict) and data.get("error") == "auth_required":
                return "orrery"
        return "other"
    except Exception:
        return "other"


def open_when_listening(url: str, port: int, timeout: float = 30) -> None:
    def wait_and_open():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if probe(port) == "orrery":
                webbrowser.open(url)
                return
            time.sleep(0.3)
    threading.Thread(target=wait_and_open, daemon=True).start()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ORRERY for Windows host")
    parser.add_argument("--host", default=os.environ.get("ORRERY_WIN_HOST", "127.0.0.1"),
                        help="address to bind (default 127.0.0.1; 127.0.0.1 is always kept for local hooks)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ORRERY_WIN_PORT", "8791")))
    parser.add_argument("--hub-db", default=os.environ.get("ORRERY_HUB_DB"))
    parser.add_argument("--allow-host", action="append", default=[],
                        help="additional allowed Host/Origin (repeatable; e.g. mypc.tail1234.ts.net or 100.x.y.z:8791)")
    parser.add_argument("--tailscale", action="store_true",
                        default=os.environ.get("ORRERY_WIN_TAILSCALE", "").strip().lower() in ("1", "true", "yes"),
                        help="allow access from this machine's Tailscale IP and MagicDNS name")
    parser.add_argument("--rotate-token", action="store_true",
                        help="generate a new remote access token (invalidates existing mobile cookies)")
    parser.add_argument("--open", action="store_true", help="open the page in the default browser")
    args = parser.parse_args(argv)

    raw_allow: list[str] = []
    env_allow = os.environ.get("ORRERY_WIN_ALLOW_HOSTS", "")
    if env_allow:
        raw_allow.extend(h.strip() for h in env_allow.split(",") if h.strip())
    raw_allow.extend(args.allow_host)

    try:
        plan = plan_network(args.host, raw_allow, args.tailscale)
    except ValueError as exc:
        print(f"Invalid --host: {exc}", file=sys.stderr, flush=True)
        return 1
    if plan.warning:
        print(f"Warning: {plan.warning}", file=sys.stderr, flush=True)

    url = f"http://127.0.0.1:{args.port}/"
    found = probe(args.port)
    if found == "orrery":
        # One host per PC owns the terminals; a second one would only fail to bind.
        if args.rotate_token:
            print("Warning: ORRERY is already running; stop the host before using --rotate-token.",
                  file=sys.stderr, flush=True)
        existing_url = url
        token_path = programs.state_dir() / "remote_token"
        if token_path.is_file():
            saved = token_path.read_text(encoding="utf-8").strip()
            if saved:
                existing_url = f"{url}?token={saved}"
        print(f"ORRERY for Windows is already running: {existing_url}", flush=True)
        if args.open:
            webbrowser.open(existing_url)
        return 0
    if found == "other":
        print(f"Port {args.port} is used by another program. Use --port or ORRERY_WIN_PORT.",
              file=sys.stderr, flush=True)
        return 1

    auth_token = load_or_create_token(rotate=args.rotate_token) if plan.remote_enabled else None
    suffix = f"?token={auth_token}" if auth_token else ""
    open_url = f"{url}{suffix}"
    print(f"ORRERY for Windows: {open_url}", flush=True)
    if plan.ts_ip or plan.ts_dns:
        if plan.ts_ip:
            print(f"  Tailscale (direct):   http://{plan.ts_ip}:{args.port}/{suffix}", flush=True)
        if plan.ts_dns:
            print(f"  Tailscale (MagicDNS): http://{plan.ts_dns}:{args.port}/{suffix}", flush=True)
            print(f"  Tailscale HTTPS (after `tailscale serve --bg http://127.0.0.1:{args.port}`): "
                  f"https://{plan.ts_dns}/{suffix}", flush=True)
            print(f"  Mobile UI (HTTPS):    https://{plan.ts_dns}/mobile{suffix}", flush=True)
            print("  NOTE: Never use `tailscale funnel` (it exposes your machine to the public internet).",
                  flush=True)
    elif plan.remote_enabled:
        print(f"  Remote access enabled (token required). Allowed hosts: {', '.join(plan.allow_hosts)}",
              flush=True)
    print("Closing this window stops the host and every agent it started.", flush=True)
    if args.open:
        open_when_listening(open_url, args.port)
    bind_arg: str | list[str] = plan.binds[0] if len(plan.binds) == 1 else plan.binds
    web.run_app(make_app(args.port, args.hub_db, allow_hosts=plan.allow_hosts, auth_token=auth_token),
                host=bind_arg, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
