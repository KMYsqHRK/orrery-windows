"""Use hub.db by hand: list agents, send and read mail, read and post to the board.

    python hub/cli.py agents
    python hub/cli.py send --as me --to alice "Subject" "Body"
    python hub/cli.py inbox --as me
    python hub/cli.py thread 12
    python hub/cli.py board [TOPIC]
    python hub/cli.py post --as me TOPIC "text"

Pair with ORRERY on another PC, so that agents can write to ``name@pc2``
(run pair on both, then join each one's code on the other):

    python hub/cli.py peer pair [--label pc1] [--ip 192.168.1.20]
    python hub/cli.py peer join
    python hub/cli.py peer status
    python hub/cli.py peer access pc2 full|mail
    python hub/cli.py peer log
    python hub/cli.py peer remove pc2

``--as`` registers that name if it is new, so a person can take part too.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from host.peers import PeerError  # noqa: E402
from hub.db import Hub, HubError, IMPORTANCE  # noqa: E402
from hub.mcp_server import format_messages  # noqa: E402


def tailscale_ip() -> str | None:
    from host.server import tailscale_info
    try:
        return tailscale_info()[1]
    except RuntimeError:
        return None


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:  # NUL, for one, calls itself a terminal on Windows.
        return False


ACCESS = {"mail": "mail only", "full": "full access"}


def ask_code() -> str:
    try:
        return input("Pairing code of the other PC: ")
    except EOFError:
        raise PeerError("no pairing code was given") from None


KEYS = {"\r": "Enter", "\t": "Tab", " ": "Space", "\x1b": "Esc",
        "\x1b[A": "Up", "\x1b[B": "Down", "\x1b[C": "Right", "\x1b[D": "Left"}


def plain(value: object) -> str:
    """Without control characters, which a terminal would obey instead of showing."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", "" if value is None else str(value))


def format_operation(row: dict) -> str:
    try:
        when = datetime.fromisoformat(row["ts"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        when = "?"
    peer, agent, kind, result = (plain(row.get(name)) for name in ("peer", "agent", "kind", "result"))
    key = str(row.get("key") or "")
    lines = [f"{when}  {peer} -> {agent}  {kind}{key and ' '}{KEYS.get(key) or plain(key)}: {result}"]
    for name in ("question", "text"):
        lines += [f"    {'? ' if name == 'question' else ''}{plain(line)}"
                  for line in str(row.get(name) or "").splitlines()]
    return "\n".join(lines)


def peer_command(args, hub: Hub) -> int:
    from host import peers

    if args.action == "pair":
        old = peers.load()
        config, new = peers.pair(args.label, args.ip, args.port, renew=args.renew, tailscale=tailscale_ip)
        print(f"This PC:      {config.label} ({config.ip}:{config.port})")
        print(f"Fingerprint:  {peers.short(config.sha256)}")
        print(f"Valid until:  {config.expires[:10]}")
        if new and config.peers:
            print(f"The certificate is new: join this code again on {', '.join(config.peers)}.")
        elif config.peers and (old.label, old.ip, old.port) != (config.label, config.ip, config.port):
            print(f"This PC's name or address changed: join this code again on {', '.join(config.peers)}.")
        print("\nOn the other PC, run 'python hub\\cli.py peer join' and paste this line "
              "(it holds no secret):\n")
        print(peers.encode(config))
        return 0
    if args.action == "join":
        label, peer = peers.decode(args.code or ask_code())
        config = peers.check_join(label, peer)  # Before a person compares fingerprints for nothing.
        if label in config.peers and config.peers[label].sha256 != peer.sha256:
            print(f"This replaces the certificate {label} had until now.")
        print(f"Other PC:     {label} ({peer.ip}:{peer.port})")
        print(f"Fingerprint:  {peers.short(peer.sha256)}")
        print("Its agents can then send mail that yours act on: pair only with PCs you trust.")
        by_hand = args.fingerprint is None
        if peers.access_after_join(config, label, peer, by_hand) == peers.FULL:
            print(f"{label} keeps full access: it can run commands on this PC.")
        elif any(known.access == peers.FULL for name, known in config.peers.items()
                 if name == label or known.sha256 == peer.sha256):
            print(f"{label} will have mail only: this does not carry over the full access given before. "
                  f"To give it again: peer access {label} full")
        if args.fingerprint is not None:
            if args.fingerprint.strip().lower() != peers.short(peer.sha256):
                raise HubError("the fingerprint is not the same; nothing was changed")
        elif not confirm("Is this the fingerprint the other PC shows? [y/N] "):
            raise HubError("not confirmed; nothing was changed")
        for old in peers.join(label, peer, confirmed=by_hand):
            hub.forget_peer(old)
        print(f"Paired with {label}. A running host takes this up by itself. If {label} cannot connect,"
              f" let Windows Firewall accept TCP port {peers.load().port} on this PC.")
        return 0
    if args.action == "access":
        label = args.label.lower()
        config = peers.load()
        if config is None or label not in config.peers:
            raise PeerError(f"{label} is not paired with this PC")
        if args.access == peers.FULL and config.peers[label].access != peers.FULL:
            print(f"With full access, {label} can read the conversations and screens of this PC's agents, "
                  "secrets in them included,\ncan see who writes to whom here and about what, and can give them instructions and approve what they ask for. "
                  f"So {label}, or anyone who takes it over,\ncan run commands on this PC.")
            if not confirm(f"Give {label} full access? [y/N] "):  # On purpose no option that skips this.
                raise HubError("not confirmed by a person at the keyboard; nothing was changed")
        peers.set_access(label, args.access)
        print(f"{label} has {ACCESS[args.access]} on this PC. "
              f"What this PC may do on {label} is decided over there.")
        return 0
    if args.action == "log":
        from host import operations

        rows = operations.recent(operations.log_path(), max(1, args.n))
        for row in rows:
            print(format_operation(row))
        if not rows:
            print("No paired PC has operated an agent of this one.")
        return 0
    if args.action == "remove":
        label = args.label.lower()
        peers.remove(label)
        hub.forget_peer(label)
        print(f"{label} can no longer connect to this PC. Remove this PC over there too.")
        return 0
    return peer_status(peers, hub)


def peer_status(peers, hub: Hub) -> int:
    import asyncio
    import ssl
    from host.peer_link import Busy, Client, Refused, Unreachable

    config = peers.load()
    if config is None:
        print("This PC is not set up for pairing yet: run 'peer pair'.")
        return 0
    print(f"This PC: {config.label} ({config.ip}:{config.port}), certificate valid until {config.expires[:10]}")

    try:
        clients = [Client(peer) for peer in config.peers.values()]
    except (ssl.SSLError, OSError) as exc:
        raise PeerError(f"the certificates cannot be used ({exc}): run 'peer pair --renew' here, "
                        "then join the new code on the other PCs") from exc

    async def ask(client) -> str:
        try:
            return f"OK, {len(await client.agents())} agent(s) there"
        except (Unreachable, Busy, Refused) as exc:
            return f"NOT CONNECTED, {exc}"

    async def ask_all() -> list[str]:
        return await asyncio.gather(*(ask(client) for client in clients))

    answers, waiting = asyncio.run(ask_all()), hub.outbox_summary()
    for (label, peer), answer in zip(config.peers.items(), answers):
        pending = waiting.get(label, {}).get("pending", 0)
        print(f"{label} ({peer.ip}:{peer.port}): {answer}; it has {ACCESS[peer.access]} here; "
              f"{pending} message(s) waiting; "
              f"certificate valid until {peer.expires[:10]}")
    if not config.peers:
        print("No other PC is paired: run 'peer join' with its code.")
    return 0 if all(answer.startswith("OK") for answer in answers) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--db", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("agents")
    send = sub.add_parser("send")
    send.add_argument("--as", dest="me", required=True)
    send.add_argument("--to", required=True, help="comma-separated names")
    send.add_argument("--importance", choices=IMPORTANCE, default="normal")
    send.add_argument("--reply-to", type=int)
    send.add_argument("subject")
    send.add_argument("body", help="'-' reads stdin")
    inbox = sub.add_parser("inbox")
    inbox.add_argument("--as", dest="me", required=True)
    inbox.add_argument("--all", action="store_true", help="include read messages")
    inbox.add_argument("--peek", action="store_true", help="do not mark as read")
    thread = sub.add_parser("thread")
    thread.add_argument("thread_id")
    board = sub.add_parser("board")
    board.add_argument("topic", nargs="?")
    post = sub.add_parser("post")
    post.add_argument("--as", dest="me", required=True)
    post.add_argument("topic")
    post.add_argument("text", help="'-' reads stdin")
    peer = sub.add_parser("peer", help="pair with ORRERY on another PC")
    action = peer.add_subparsers(dest="action", required=True)
    pair = action.add_parser("pair", help="set this PC up and print its code")
    pair.add_argument("--label", help="this PC's name in addresses (default: the computer name)")
    pair.add_argument("--ip", help="this PC's address for the other one (default: its Tailscale IPv4)")
    pair.add_argument("--port", type=int, help="default 8792")
    pair.add_argument("--renew", action="store_true", help="make a new certificate now")
    join = action.add_parser("join", help="accept another PC's code")
    join.add_argument("code", nargs="?", help="asked for when left out")
    join.add_argument("--fingerprint", help="the fingerprint the other PC shows, instead of being asked")
    action.add_parser("status", help="check the connection to every paired PC")
    access = action.add_parser("access", help="choose what a paired PC may do on this one")
    access.add_argument("label")
    access.add_argument("access", choices=("mail", "full"),
                        help="mail: write to the agents here; full: also see and operate them")
    log = action.add_parser("log", help="show what paired PCs did to the agents of this one")
    log.add_argument("-n", type=int, default=20, help="how many of the latest (default: 20)")
    remove = action.add_parser("remove", help="stop accepting a PC")
    remove.add_argument("label")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    hub = Hub(args.db)
    try:
        if getattr(args, "me", None):
            hub.register(args.me, program="human")
        if args.command == "peer":
            return peer_command(args, hub)
        if args.command == "agents":
            for a in hub.agents():
                print(f"{a['name']:<24} {a['program'] or '?':<8} unread {a['unread']:<3} "
                      f"last {a['last_seen_ts']}  {a['cwd'] or ''}")
        elif args.command == "send":
            body = sys.stdin.read() if args.body == "-" else args.body
            r = hub.send(args.me, [n.strip() for n in args.to.split(",") if n.strip()],
                         args.subject, body, importance=args.importance, reply_to=args.reply_to)
            print(f"sent {r['id']} (thread {r['thread_id']}) to {', '.join(r['to'])}")
            if r["queued"]:
                print(f"waiting for the host to deliver it to {', '.join(r['queued'])}")
        elif args.command == "inbox":
            messages = hub.inbox(args.me, unread_only=not args.all, mark_read=not args.peek)
            print(format_messages(messages) if messages else "(no mail)")
        elif args.command == "thread":
            print(format_messages(hub.thread(args.thread_id)) or "(no such thread)")
        elif args.command == "board":
            if args.topic:
                for p in hub.board_read(args.topic):
                    print(f"--- {p['id']} · {p['author']} · {p['ts']}\n{p['text']}\n")
            else:
                for t in hub.board_read():
                    print(f"{t['topic']:<32} {t['posts']} post(s)  last {t['last_ts']}")
        elif args.command == "post":
            text = sys.stdin.read() if args.text == "-" else args.text
            r = hub.board_write(args.me, args.topic, text)
            print(f"posted {r['id']} to {r['topic']}")
    except (HubError, PeerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
