"""Mail between two PCs: hub.db's side, pairing, and two hosts joined over mutual TLS.

Both "PCs" run here on 127.0.0.1, each with its own state folder, hub.db
and port.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))
from hub import cli, db as hub_db  # noqa: E402
from hub.db import Hub, HubError, POSTMASTER, now as hub_now  # noqa: E402

try:
    import aiohttp
    import cryptography  # noqa: F401
    from aiohttp import web
    from host import operations, peers, programs
    from host.peer_link import MAX_VIEW, Busy, Client, NotDone, NotTrusted, NoView, PeerLink, operation, Refused, Unreachable, fit
except ImportError:  # pragma: no cover
    peers = None

ECHO = ("import sys\nprint('READY', flush=True)\n"
        "for line in sys.stdin:\n    print('GOT ' + line.strip().upper(), flush=True)\n")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def mail(**changes) -> dict:
    return {"uid": str(uuid.uuid4()), "thread_uid": str(uuid.uuid4()), "from": "alice", "to": ["bob"],
            "others": [], "subject": "hi", "body": "text", "importance": "normal",
            "ts": "2026-12-30T00:00:00.000Z", **changes}


def prompt(**changes) -> dict:
    return {"id": str(uuid.uuid4()), "kind": "submit", "text": "hello", **changes}


class PeerHubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "hub.db"
        self.hub = Hub(self.path)
        self.hub.register("alice", program="claude")
        self.hub.sync_remote("pc2", [dict(name="Bob", program="agy")])

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def test_send_queues_mail_for_another_pc(self):
        self.hub.register("carol")
        sent = self.hub.send("alice", ["bob@PC2", "carol"], "s", "b")
        self.assertEqual(sent["queued"], ["bob@PC2"])
        self.assertEqual(self.hub.outbox_due("pc2"), [sent["id"]])
        # The host here only wakes agents that are here.
        self.assertEqual([p["recipient"] for p in self.hub.pending_notifications()], ["carol"])
        out = self.hub.outbox_mail(sent["id"], "pc2", "pc1")
        self.assertEqual((out["from"], out["to"], out["others"]), ("alice", ["Bob"], ["carol@pc1"]))

    def test_unknown_remote_recipient_is_refused_at_once(self):
        for to in ("nobody@pc2", "bob@pc9", "bob@", "@pc2", "bob@pc2@pc3"):
            with self.subTest(to=to), self.assertRaises(HubError):
                self.hub.send("alice", to, "s", "b")
        self.assertEqual(self.hub.outbox_due("pc2"), [])

    def test_local_agents_cannot_pose_as_remote_ones(self):
        for name in ("bob@pc2", POSTMASTER, POSTMASTER.upper()):
            with self.subTest(name=name), self.assertRaises(HubError):
                self.hub.register(name)

    def test_receive_is_idempotent(self):
        first = mail(to=["alice", "ghost"], others=["dave@pc1"])
        answer = self.hub.receive("pc2", first)
        self.assertEqual(answer, dict(accepted=["alice"], unknown=["ghost"]))
        self.hub.register("ghost")  # Even so, the repeat gets the first answer.
        self.assertEqual(self.hub.receive("pc2", first), answer)
        box = self.hub.inbox("alice")
        self.assertEqual([m["sender"] for m in box], ["alice@pc2"])
        self.assertEqual(box[0]["recipients"], "alice, dave@pc1")
        with self.assertRaises(HubError):
            self.hub.receive("pc3", first)  # Another PC cannot probe for it.

    def test_receive_validates(self):
        bad = [dict(uid="1"), dict(thread_uid=None), dict(ts="yesterday"), dict(subject=" "),
               dict(body=None), dict(body="x" * (hub_db.MAX_BODY + 1)), dict(importance="max"),
               {"from": "eve@pc3"}, dict(to=[]), dict(to="alice"), dict(to=["a"] * 17),
               dict(ts="2026-99-99T99:99:99.999Z"), dict(ts="2026-02-30T00:00:00.000Z"),
               dict(others=""), dict(others=0), dict(others=False),
               dict(others=["bad name"])]
        for change in bad:
            with self.subTest(change=str(change)[:60]), self.assertRaises(HubError):
                self.hub.receive("pc2", mail(**{"to": ["alice"], **change}))
        self.assertEqual(self.hub.recent(), [])
        self.assertEqual(self.hub.receive("pc2", mail(to=["alice"], others=None))["accepted"], ["alice"])

    def test_unpairing_during_a_send_leaves_nothing_queued(self):
        other, real = Hub(self.path), hub_db.check_content

        def unpair(*args):  # The last step before the names are looked up.
            real(*args)
            other.forget_peer("pc2")

        try:
            with mock.patch.object(hub_db, "check_content", unpair), self.assertRaises(HubError):
                self.hub.send("alice", "bob@pc2", "s", "b")
            # Once they are looked up, another process can no longer unpair until the mail is queued.
            self.hub.sync_remote("pc2", [dict(name="bob")])
            other.db.execute("PRAGMA busy_timeout=0")
            insert, blocked = self.hub._insert, []

            def try_unpair(*args, **kwargs):
                with self.assertRaises(sqlite3.OperationalError):
                    other.forget_peer("pc2")
                blocked.append(True)
                return insert(*args, **kwargs)

            with mock.patch.object(self.hub, "_insert", try_unpair):
                self.hub.send("alice", "bob@pc2", "s", "b")
            self.assertEqual(blocked, [True])
            other.forget_peer("pc2")
            self.assertEqual(self.hub.outbox_summary(), {})
        finally:
            other.close()

    def test_sync_skips_bad_entries(self):
        self.hub.sync_remote("pc2", [None, "x", dict(), dict(name="no good"), dict(name="carol", program=7)])
        self.assertEqual([a["name"] for a in self.hub.agents() if a["peer"]], ["Bob@pc2", "carol@pc2"])

    def test_complete_list_drops_agents_that_are_gone(self):
        def remote():
            return [a["name"] for a in self.hub.agents() if a["peer"]]

        later = hub_db.now(60)
        self.hub.sync_remote("pc2", [dict(name="carol")])  # Not said to be complete.
        self.hub.sync_remote("pc3", [dict(name="dave")])
        self.assertEqual(remote(), ["Bob@pc2", "carol@pc2", "dave@pc3"])
        self.hub.sync_remote("pc2", [dict(name="carol")], complete_since=hub_db.now(-60))
        self.assertIn("Bob@pc2", remote())  # Heard from after the list was asked for.
        self.hub.sync_remote("pc2", [dict(name="carol")], complete_since=later)
        self.assertEqual(remote(), ["carol@pc2", "dave@pc3"])
        self.hub.sync_remote("pc2", [dict(name="bob")], complete_since=later)
        self.assertEqual(remote(), ["Bob@pc2", "dave@pc3"])

    def test_outbox_mail_writes_only_for_an_old_thread(self):
        sent = self.hub.send("alice", "bob@pc2", "s", "b")
        with mock.patch.object(self.hub, "write", side_effect=AssertionError):
            out = self.hub.outbox_mail(sent["id"], "pc2", "pc1")
        self.hub.db.execute("UPDATE messages SET thread_uid=NULL")
        renewed = self.hub.outbox_mail(sent["id"], "pc2", "pc1")["thread_uid"]
        self.assertNotIn(renewed, (None, out["thread_uid"]))
        self.assertEqual(self.hub.outbox_mail(sent["id"], "pc2", "pc1")["thread_uid"], renewed)

    def test_attempts_count_only_the_message_itself(self):
        sent = self.hub.send("alice", "bob@pc2", "s", "b")
        self.hub.outbox_retry("pc2", "off", 0)
        self.assertEqual(self.hub.outbox_attempts(sent["id"], "pc2"), 0)
        self.hub.outbox_retry("pc2", "HTTP 500", 0, sent["id"])
        self.assertEqual(self.hub.outbox_attempts(sent["id"], "pc2"), 1)

    def test_newer_schema_is_refused_and_the_file_released(self):
        path = Path(self.tmp.name) / "newer.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA user_version={hub_db.SCHEMA_VERSION + 1}")
        with self.assertRaises(HubError) as caught:  # Holding the traceback keeps the Hub alive.
            Hub(path)
        path.unlink()
        self.assertIn("newer", str(caught.exception))

    def test_failure_is_reported_once_to_the_sender(self):
        sent = self.hub.send("alice", "bob@pc2", "plan", "b")
        self.hub.outbox_fail(sent["id"], "pc2", "because")
        self.hub.outbox_fail(sent["id"], "pc2", "because")
        box = self.hub.inbox("alice")
        self.assertEqual([(m["sender"], m["subject"], m["thread_id"]) for m in box],
                         [(POSTMASTER, "Not delivered: plan", sent["thread_id"])])
        self.assertIn("Bob@pc2: because", box[0]["body"])
        self.assertNotIn(POSTMASTER, [a["name"] for a in self.hub.agents()])
        with self.assertRaises(HubError):
            self.hub.send("alice", POSTMASTER, "s", "b")

    def test_mcp_tools_tell_remote_agents_apart(self):
        from hub.mcp_server import Server
        server = Server(self.hub, "alice")
        self.assertIn("- Bob@pc2 · agy · on another PC", server.call("list_agents", {}))
        said = server.call("send_message", dict(to=["bob@pc2"], subject="s", body="b"))
        self.assertIn("Not delivered yet to bob@pc2", said)
        said = server.call("send_message", dict(to=["alice"], subject="s", body="b"))
        self.assertNotIn("Not delivered", said)

    def test_expiry(self):
        self.hub.send("alice", "bob@pc2", "s", "b")
        self.assertEqual(self.hub.outbox_expire(3600), 0)
        self.assertEqual(self.hub.outbox_expire(-1), 1)
        self.assertEqual(len(self.hub.inbox("alice")), 1)

    def test_forget_peer(self):
        self.hub.send("alice", "bob@pc2", "s", "b")
        self.hub.forget_peer("pc2")
        self.assertEqual([a["name"] for a in self.hub.agents()], ["alice"])
        self.assertEqual(len(self.hub.inbox("alice")), 1)
        with self.assertRaises(HubError):
            self.hub.send("alice", "bob@pc2", "s", "b")
        self.hub.sync_remote("pc2", [dict(name="bob")])  # Paired again.
        self.hub.send("alice", "bob@pc2", "s", "b")

    def test_migration_keeps_mail_and_a_backup(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(hub_db.SCHEMA + """
            PRAGMA user_version=1;
            INSERT INTO agents VALUES (1, 'alice', 'claude', 'C:\\x', 't', 't'), (2, 'bob', 'agy', NULL, 't', 't');
            INSERT INTO messages VALUES (1, 1, '1', 'q', 'normal', 'question', 't'),
                                        (2, 2, '1', 're: q', 'high', 'answer', 't');
            INSERT INTO message_recipients VALUES (1, 2, 'to', 't', 't'), (2, 1, 'to', NULL, NULL);
            INSERT INTO board VALUES (1, 'plan', 1, 'note', 't');
        """)
        old.close()
        hub = Hub(path)
        try:
            self.assertEqual([m["body"] for m in hub.thread("1")], ["question", "answer"])
            self.assertEqual([m["subject"] for m in hub.inbox("alice")], ["re: q"])
            self.assertEqual(hub.board_read("plan")[0]["text"], "note")
            hub.sync_remote("pc2", [dict(name="carol")])
            reply = hub.send("alice", "carol@pc2", "fwd", "b", reply_to=1)  # An old thread goes abroad.
            self.assertEqual(reply["thread_id"], "1")
            out = hub.outbox_mail(reply["id"], "pc2", "pc1")
            uids = {r[0] for r in hub.db.execute("SELECT thread_uid FROM messages WHERE thread_id='1'")}
            self.assertEqual(uids, {out["thread_uid"]})
        finally:
            hub.close()
        backup = sqlite3.connect(Path(self.tmp.name) / "old.db.v1.bak")
        self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(backup.execute("SELECT count(*) FROM messages").fetchone()[0], 2)
        backup.close()
        self.assertEqual(list(Path(self.tmp.name).glob("hub.db.v*")), [])  # A new file needs none.


class Pc:
    """One PC: a state folder, a hub, and a PeerLink that can be stopped and started."""

    def __init__(self, root: Path, label: str):
        self.state, self.label, self.port = root / label, label, free_port()
        self.hub = Hub(self.state / "hub.db")
        self.link = self.task = None
        self.done: list[dict] = []  # What other PCs had done here.

    @contextlib.contextmanager
    def here(self):
        with mock.patch.dict(os.environ, ORRERY_WIN_STATE=str(self.state)):
            yield

    def pair(self, **kwargs) -> str:
        with self.here():
            config, _ = peers.pair(self.label, "127.0.0.1", self.port, **kwargs)
            return peers.encode(config)

    def join(self, code: str) -> None:
        with self.here():
            peers.join(*peers.decode(code))

    def allow(self, label: str, access: str) -> None:
        with self.here():
            peers.set_access(label, access)

    async def view(self, name: str) -> dict:
        if name.lower() != "alice":
            raise KeyError(name)
        return dict(supported=True, messages=[dict(role="user", text="hello")], rows=["$ "],
                    status="running", activity="idle", operable=True, question="", seen="")

    async def act(self, label: str, asked: dict) -> str | None:
        if asked["name"] != "alice":
            raise KeyError(asked["name"])
        self.done.append(asked)
        return None

    def start(self) -> None:
        with self.here():
            self.link = PeerLink(self.hub, view_here=self.view, act_here=self.act, tick=0.05, roster=0.5, first_delay=0.1, max_delay=0.3, reopen=0.2)
        self.task = asyncio.get_running_loop().create_task(self.link.run())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def client(self, other: "Pc") -> Client:
        with self.here():
            return Client(peers.load().peers[other.label])


async def until(check, timeout: float = 15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


@unittest.skipUnless(peers is not None, "needs aiohttp and cryptography")
class PeerLinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.one, self.two, self.three = Pc(root, "pc1"), Pc(root, "pc2"), Pc(root, "pc3")
        self.one.hub.register("alice", program="claude", cwd="C:\\secret")
        self.two.hub.register("bob", program="agy")
        code1, code2 = self.one.pair(), self.two.pair()
        self.one.join(code2)
        self.two.join(code1)

    async def asyncTearDown(self):
        for pc in (self.one, self.two, self.three):
            await pc.stop()
            pc.hub.close()
        self.tmp.cleanup()

    async def connect(self):
        self.one.start()
        self.two.start()
        await until(lambda: self.one.hub.known_peers() and self.two.hub.known_peers())

    def bodies(self, pc: Pc, name: str) -> list[str]:
        return [m["body"] for m in pc.hub.inbox(name, unread_only=False, mark_read=False)]

    async def test_mail_and_answer_share_one_thread(self):
        await self.connect()
        remote = [a for a in self.two.hub.agents() if a["peer"]]
        self.assertEqual([(a["name"], a["cwd"]) for a in remote], [("alice@pc1", None)])
        sent = self.one.hub.send("alice", "bob@pc2", "q", "質問 😀" + "あ" * 60000, importance="high")
        [got] = await until(lambda: self.two.hub.inbox("bob"))
        self.assertEqual((got["sender"], got["importance"], got["body"][:4]), ("alice@pc1", "high", "質問 😀"))
        self.two.hub.send("bob", "alice@pc1", "re: q", "answer", reply_to=got["id"])
        [back] = await until(lambda: self.one.hub.inbox("alice"))
        self.assertEqual((back["sender"], back["thread_id"]), ("bob@pc2", sent["thread_id"]))
        self.assertEqual(len(self.one.hub.thread(sent["thread_id"])), 2)
        self.assertEqual(len(self.two.hub.thread(got["thread_id"])), 2)

    async def test_mail_waits_for_a_pc_that_is_off(self):
        await self.connect()
        await self.two.stop()
        for body in ("one", "two"):
            self.one.hub.send("alice", "bob@pc2", "s", body)
        await until(lambda: (self.one.hub.outbox_summary().get("pc2") or {}).get("last_error"))
        self.two.start()
        await until(lambda: not self.one.hub.outbox_summary())
        self.assertEqual(self.bodies(self.two, "bob"), ["one", "two"])
        self.assertEqual(self.one.hub.inbox("alice"), [])

    async def test_lost_answer_does_not_duplicate(self):
        await self.connect()
        real, calls = Client.deliver, []

        async def lossy(client, message):
            result = await real(client, message)
            calls.append(message["uid"])
            if len(calls) == 1:
                raise Unreachable("the answer got lost")
            return result

        with mock.patch.object(Client, "deliver", lossy):
            self.one.hub.send("alice", "bob@pc2", "s", "once")
            await until(lambda: not self.one.hub.outbox_summary())
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.bodies(self.two, "bob"), ["once"])

    async def test_busy_backs_off_and_is_logged_once(self):
        await self.connect()
        link, real, delays = self.one.link, self.one.hub.outbox_retry, []
        link.first_delay, link.max_delay = 0.01, 0.05

        def retry(peer, error, delay, message_id=None):
            delays.append(delay)
            real(peer, error, delay, message_id)

        with mock.patch.object(Client, "deliver", side_effect=Busy("HTTP 500")), \
                mock.patch.object(self.one.hub, "outbox_retry", retry), \
                mock.patch("host.peer_link.log") as log:
            self.one.hub.send("alice", "bob@pc2", "s", "late")
            await until(lambda: len(delays) >= 4)
        self.assertEqual(delays[:4], [0.01, 0.02, 0.04, 0.05])
        self.assertEqual(sum("HTTP 500" in str(call) for call in log.call_args_list), 1)
        await until(lambda: self.bodies(self.two, "bob") == ["late"])

    async def test_removing_the_configuration_bounces_what_waits(self):
        await self.connect()
        await self.two.stop()
        self.one.hub.send("alice", "bob@pc2", "s", "b")
        path = self.one.state / "peers.json"
        good = path.read_bytes()
        path.write_bytes(b"{ broken")  # A mistake to repair, not an unpairing.
        await until(lambda: self.one.link.config is None)
        self.assertEqual(self.one.hub.known_peers(), ["pc2"])
        self.assertIn("pc2", self.one.hub.outbox_summary())
        path.write_bytes(good)
        await until(lambda: self.one.link.config)
        path.unlink()
        [notice] = await until(lambda: self.one.hub.inbox("alice"))
        self.assertIn("no longer paired", notice["body"])
        self.assertEqual((self.one.hub.known_peers(), self.one.hub.outbox_summary()), ([], {}))

    async def test_stranded_mail_bounces_on_reload(self):
        self.one.hub.sync_remote("pc9", [dict(name="old")])
        self.one.hub.send("alice", "old@pc9", "s", "b")
        self.one.hub.db.execute("UPDATE agents SET gone=1 WHERE peer='pc9'")
        self.one.start()
        [notice] = await until(lambda: self.one.hub.inbox("alice"))
        self.assertIn("old@pc9", notice["body"])

    async def test_remote_agents_for_the_graph(self):
        self.two.hub.register("removed")  # Known to pc2's hub, not in its host's roster.
        self.one.start()
        self.two.start()
        self.two.link.roster_here = lambda: {"bob"}
        link = self.one.link
        bob = dict(name="bob@pc2", program="agy", peer="pc2", connected=True)
        await until(lambda: link.remote_agents() == [bob])
        self.assertIn("removed@pc2", [a["name"] for a in self.one.hub.agents()])  # Can still get mail.
        link.next_roster["pc2"] = time.monotonic() + 60  # Its mail alone makes a new agent appear.
        self.two.hub.register("carol")
        self.two.hub.send("carol", "alice@pc1", "s", "b")
        await until(lambda: "carol@pc2" in [a["name"] for a in link.remote_agents()])
        link.next_roster.clear()  # The next list has the last word.
        await until(lambda: link.remote_agents() == [bob])
        await self.two.stop()
        await until(lambda: link.remote_agents() == [dict(bob, connected=False)])
        with self.one.here():
            peers.remove("pc2")
        await until(lambda: link.remote_agents() == [])

    async def test_mail_while_the_list_is_fetched_keeps_its_sender_in_the_graph(self):
        await self.connect()
        link, real = self.one.link, Client.agents
        names = lambda: [a["name"] for a in link.remote_agents()]  # noqa: E731
        await until(lambda: names() == ["bob@pc2"])
        fetched, answered = asyncio.Event(), asyncio.Event()

        async def slow(client):
            rows = await real(client)
            if client is link.clients["pc2"]:
                fetched.set()
                await answered.wait()
            return rows

        with mock.patch.object(Client, "agents", slow):
            await asyncio.wait_for(fetched.wait(), 15)  # This list does not have carol yet.
            self.two.hub.register("carol")
            self.two.hub.send("carol", "alice@pc1", "s", "b")
            await until(lambda: self.one.hub.inbox("alice"))
            link.roster = 60
            link.next_roster["pc2"] = time.monotonic() + 60  # No later list may help.
            answered.set()
            await until(lambda: "pc2" not in link.tasks)
        self.assertEqual(names(), ["bob@pc2", "carol@pc2"])

    async def test_agents_no_longer_listed_disappear(self):
        await self.connect()
        self.one.hub.sync_remote("pc2", [dict(name="ghost")])
        await until(lambda: [a["name"] for a in self.one.hub.agents() if a["peer"]] == ["bob@pc2"])

    async def test_unknown_agent_there_bounces(self):
        await self.connect()
        self.one.hub.sync_remote("pc2", [dict(name="ghost")])
        self.one.hub.send("alice", ["bob@pc2", "ghost@pc2"], "s", "b")
        [notice] = await until(lambda: self.one.hub.inbox("alice"))
        self.assertEqual(notice["sender"], POSTMASTER)
        self.assertIn("ghost@pc2", notice["body"])
        self.assertNotIn("bob@pc2", notice["body"])
        self.assertEqual(self.bodies(self.two, "bob"), ["b"])

    async def test_only_paired_certificates_get_in(self):
        await self.connect()
        # pc3 holds pc1's code, but pc1 never joined pc3's.
        self.three.pair()
        with self.one.here():
            code1 = peers.encode(peers.load())
        self.three.join(code1)
        with self.assertRaises(NotTrusted):
            await self.three.client(self.one).agents()
        # No certificate at all.
        async with aiohttp.ClientSession() as http:
            with self.assertRaises(aiohttp.ClientError):
                async with http.get(f"https://127.0.0.1:{self.one.port}/api/peer/agents", ssl=False) as answer:
                    await answer.read()

    async def test_several_pcs_are_all_accepted(self):
        with self.one.here():
            code1 = peers.encode(peers.load())
        self.one.join(self.three.pair())
        self.three.join(code1)
        self.one.start()
        await until(lambda: self.one.link.runner)
        for pc in (self.two, self.three):
            self.assertEqual([a["name"] for a in await pc.client(self.one).agents()], ["alice"])

    async def test_sender_does_not_talk_to_an_impostor(self):
        await self.connect()
        await self.two.stop()
        # Something else now answers at pc2's address, and would take the mail.
        self.three.port = self.two.port
        self.three.hub.register("bob")
        with self.one.here():
            code1 = peers.encode(peers.load())
        self.three.pair()
        self.three.join(code1)
        self.three.start()
        await until(lambda: self.three.link.runner)
        self.one.hub.send("alice", "bob@pc2", "s", "secret")
        await until(lambda: "not the paired one" in
                    str((self.one.hub.outbox_summary().get("pc2") or {}).get("last_error")))
        self.assertEqual(self.bodies(self.three, "bob"), [])

    async def test_expired_certificates_are_refused_and_renewal_recovers(self):
        # pc2's certificate ended, with pc1 still holding it.
        with self.two.here():
            sha256, expires = peers.make_identity("127.0.0.1", days=-0.01)
            config = peers.load()
            config.sha256, config.expires = sha256, expires
            peers.save(config)
            _, peer = peers.decode(peers.encode(config))
        with self.assertRaises(peers.PeerError), self.one.here():
            peers.join("pc2", peer)
        with self.one.here():
            config = peers.load()
            config.peers["pc2"] = peer
            peers.save(config)
        self.one.start()
        self.two.start()
        await until(lambda: self.one.link.runner and self.two.link.runner)
        with self.assertRaises(NotTrusted) as caught:
            await self.one.client(self.two).agents()
        self.assertIn("expired", str(caught.exception))
        with self.assertRaises(NotTrusted):
            await self.two.client(self.one).agents()
        self.one.join(self.two.pair())  # Notices by itself that a new one is due.
        await until(lambda: self.one.hub.known_peers() and self.two.hub.known_peers())

    async def test_pairing_changes_apply_without_a_restart(self):
        await self.connect()
        link = self.one.link
        self.three.hub.register("carol")
        self.one.join(self.three.pair())
        with self.one.here():
            self.three.join(peers.encode(peers.load()))
        self.three.start()
        await until(lambda: self.one.hub.known_peers() == ["pc2", "pc3"])
        self.one.hub.send("alice", ["bob@pc2", "carol@pc3"], "s", "both")
        [got] = await until(lambda: self.three.hub.inbox("carol"))
        self.assertEqual(got["recipients"], "carol, bob@pc2")
        with self.one.here():
            peers.remove("pc2")
        await until(lambda: self.one.hub.known_peers() == ["pc3"])
        with self.assertRaises(NotTrusted):
            await self.two.client(self.one).agents()
        self.assertIs(self.one.link, link)
        self.assertFalse(self.one.task.done())

    async def test_listener_serves_nothing_else(self):
        await self.connect()
        tls = self.two.client(self.one).tls
        async with aiohttp.ClientSession(headers={"X-Orrery": "1"}) as http:
            base = f"https://127.0.0.1:{self.one.port}"
            for method, path in (("GET", "/"), ("GET", "/api/state"), ("GET", "/ws/alice"),
                                 ("POST", "/api/agents/alice/input"), ("POST", "/api/agents")):
                async with http.request(method, base + path, ssl=tls) as answer:
                    self.assertEqual(answer.status, 404, path)
            async with http.get(base + "/api/peer/agents", ssl=tls,
                                headers={"Origin": "https://evil.example"}) as answer:
                self.assertEqual(answer.status, 403)
            for body, status in ((dict(mail(to=["alice"]), protocol=99), 426), ([], 400),
                                 (dict(mail(to=["alice"], subject="\ud800"), protocol=1), 400)):
                async with http.post(base + "/api/peer/messages", ssl=tls, json=body) as answer:
                    self.assertEqual(answer.status, status)
        self.assertEqual(self.one.hub.inbox("alice"), [])

    async def test_view_needs_full_access(self):
        await self.connect()
        client = self.two.client(self.one)

        async def refusal(name="alice"):
            with self.assertRaises(Refused) as caught:
                await client.request("GET", f"/api/peer/agents/{name}/view")
            return str(caught.exception)

        self.assertEqual(await refusal(), "no_access")
        self.assertEqual(await refusal("nobody"), "no_access")  # Nor does it tell who is here.
        self.two.allow("pc1", "full")  # What pc2 allows changes nothing on pc1.
        self.assertEqual(await refusal(), "no_access")

        self.one.allow("pc2", "full")
        await until(lambda: self.one.link.config.peers["pc2"].access == "full" and self.one.link.runner)
        view = await client.request("GET", "/api/peer/agents/ALICE/view")
        self.assertEqual((view["messages"][0]["text"], view["rows"]), ("hello", ["$ "]))
        self.assertEqual(await refusal("nobody"), "no_such_agent")
        self.assertEqual(await refusal("..%2Falice"), "no_such_agent")

        # Taking it back counts at once, even before the host takes up the change...
        self.one.link.reload = mock.AsyncMock()
        self.one.allow("pc2", "mail")
        self.assertEqual(self.one.link.config.peers["pc2"].access, "full")
        self.assertEqual(await refusal(), "no_access")
        # ...or while the view is being put together.
        self.one.allow("pc2", "full")

        async def slow(name):
            self.one.allow("pc2", "mail")
            return await self.one.view(name)

        with mock.patch.object(self.one.link, "view_here", slow):
            self.assertEqual(await refusal(), "no_access")
        self.one.allow("pc2", "full")
        (self.one.state / "peers.json").write_text("{", encoding="utf-8")
        self.assertEqual(await refusal(), "no_access")

    async def test_mail_there_is_for_full_access(self):
        hub = self.one.hub
        for name in ("carol", "dave"):
            hub.register(name)
        hub.send("alice", "carol", "first", "the body stays here", importance="high")
        await self.connect()

        async def asked():
            """What pc2's pages get, once it has asked pc1 again."""
            await until(lambda: "pc1" in self.two.link.connected)  # Else it would not ask.
            self.two.link.next_mail.clear()
            self.two.link.remote_mail()
            await asyncio.gather(*self.two.link.mail_tasks.values())
            return self.two.link.remote_mail()

        self.assertEqual(await asked(), {})
        with self.assertRaisesRegex(Refused, "no_access"):
            await self.two.client(self.one).mail()
        self.one.allow("pc2", "full")
        await until(lambda: self.one.link.config.peers["pc2"].access == "full" and self.one.link.runner)
        [seen] = (await asked())["pc1"]
        self.assertEqual({**seen, "id": 0, "ts": ""}, dict(
            id=0, sender="alice@pc1", recipients="carol@pc1", subject="first", importance="high", ts=""))
        self.assertLess(abs(datetime.fromisoformat(seen["ts"]).timestamp() - time.time()), 30)
        raw = await self.two.client(self.one).request("GET", "/api/peer/mail")
        self.assertNotIn("the body", json.dumps(raw))

        # What pc2 got itself it draws already; the rest of a list of recipients stays.
        hub.send("alice", ["carol", "bob@pc2"], "both", "x")
        hub.receive("pc2", mail(to=["alice"], subject="from pc2", ts=hub_now()))
        hub.sync_remote("pc3", [dict(name="eve")])
        hub.receive("pc3", mail(to=["alice"], subject="from pc3", ts=hub_now(), **{"from": "eve"}))
        hub.send("alice", ["dave", "eve@pc3"], "partly", "x")
        hub.send("alice", "eve@pc3", "to pc3", "x")
        self.assertEqual([(m["subject"], m["recipients"]) for m in (await asked())["pc1"]],
                         [("first", "carol@pc1"), ("partly", "dave@pc1")])
        self.one.link.roster_here = lambda: {"alice", "carol"}  # dave was removed from the roster.
        self.assertEqual([m["subject"] for m in (await asked())["pc1"]], ["first"])
        self.one.link.roster_here = None
        with hub.write() as db:
            db.execute("UPDATE messages SET created_ts=? WHERE subject='first'", (hub_now(-3600),))
        self.assertEqual([m["subject"] for m in (await asked())["pc1"]], ["partly"])

        good = dict(id=1, age=5, subject="a\x1bb", to=["x"], importance="loud") | {"from": "y"}
        odd = [None, [], 1, "x", {}, dict(good, id="1"), dict(good, id=True), dict(good, age=float("nan")),
               dict(good, age=-1), dict(good, age=1e300), dict(good, to="x"), dict(good, to=["x@y"]), dict(good, to=[]), dict(good, to=["x"] * 17),
               dict(good, subject=None), dict(good, **{"from": "a, b"}), good]
        with mock.patch.object(Client, "request", return_value=dict(protocol=1, mail=odd)):
            [only] = await self.two.client(self.one).mail()
        self.assertEqual((only["subject"], only["importance"]), ("ab", "normal"))

        for problem, left in ((Unreachable, ["pc1"]), (Busy, ["pc1"]), (NotTrusted, [])):  # Unpaired there.
            # Not "request": the list of agents is fetched meanwhile, and pc1 would count as gone.
            with mock.patch.object(Client, "mail", side_effect=problem("x")):
                self.assertEqual(list(await asked()), left, problem)
        self.assertEqual(list(await asked()), ["pc1"])

        # With no page asking, nothing is fetched; taken back, nothing is kept.
        self.assertEqual(self.two.link.mail_tasks, {})
        self.one.link.reload = mock.AsyncMock()
        self.one.allow("pc2", "mail")
        self.assertEqual(await asked(), {})

    async def test_why_an_agent_cannot_be_viewed(self):
        async def problem(address="alice@pc1"):
            with self.assertRaises(NoView) as caught:
                await self.two.link.view(address)
            return str(caught.exception)

        await self.connect()
        self.assertEqual(await problem(), "no_access")
        self.one.allow("pc2", "full")
        await until(lambda: self.one.link.config.peers["pc2"].access == "full" and self.one.link.runner)
        view = await self.two.link.view("alice@PC1")
        self.assertEqual(view, dict(await self.one.view("alice"),
                                    messages=[dict(role="user", text="hello", ts="", tools=[])]))
        old = {name: value for name, value in view.items() if name not in ("operable", "question", "seen")}
        with mock.patch.object(Client, "request", return_value=dict(old, protocol=1)):  # 1.6.0
            self.assertEqual(await self.two.link.view("alice@pc1"), dict(old, operable=False, question="", seen=""))
        self.assertEqual(await problem("nobody@pc1"), "no_such_agent")
        for address in ("..@pc1", "a/b@pc1", "a?b@pc1", "@pc1"):
            self.assertEqual(await problem(address), "no_such_agent", address)
        for address in ("alice@pc9", "alice", "alice@"):
            self.assertEqual(await problem(address), "not_paired", address)

        broken = ({}, dict(view, messages=[None]), dict(view, rows=[1]), dict(view, messages=""),
                  dict(view, status=None), dict(view, activity={}))
        for answer in broken:
            with mock.patch.object(Client, "request", return_value=dict(answer, protocol=1)):
                self.assertEqual(await problem(), "failed", answer)
        odd = [dict(role="x y", text=1, ts={}, tools="abc"), dict(role=["user"], tools=[None, dict(name=1, more=2)])]
        with mock.patch.object(Client, "request", return_value=dict(view, messages=odd, protocol=1)):
            nothing = dict(role="assistant", text="", ts="")
            self.assertEqual((await self.two.link.view("alice@pc1"))["messages"],
                             [dict(nothing, tools=[]), dict(nothing, tools=[dict(name="", summary="")])])
        with mock.patch.object(Client, "request", return_value=dict(view, protocol=2)):
            self.assertEqual(await problem(), "outdated")
        with mock.patch.object(self.one.link, "view_here", side_effect=RuntimeError):
            self.assertEqual(await problem(), "failed")

        # A host from before views: nothing at the path, and mail goes on.
        await self.one.stop()
        with mock.patch.object(PeerLink, "get_view", side_effect=web.HTTPNotFound):
            self.one.start()
            await until(lambda: self.one.link.runner)
            self.assertEqual(await problem(), "outdated")
            self.two.hub.send("bob", "alice@pc1", "s", "still works")
            await until(lambda: self.bodies(self.one, "alice"))
        await self.one.stop()
        self.assertEqual(await problem(), "offline")
        with self.one.here():
            peers.remove("pc2")
            peers.join(*peers.decode(self.three.pair()))
        self.one.start()
        await until(lambda: self.one.link.runner)
        self.assertEqual(await problem(), "untrusted")

    async def full(self):
        """Both run, and pc2 has full access on pc1."""
        await self.connect()
        self.one.allow("pc2", "full")
        await until(lambda: self.one.link.config.peers["pc2"].access == "full" and self.one.link.runner)

    async def refusal(self, address="alice@pc1", **asked) -> str:
        with self.assertRaises(NotDone) as caught:
            await self.two.link.act(address, prompt(**asked))
        return str(caught.exception)

    async def test_operating_needs_full_access(self):
        await self.connect()
        self.assertEqual(await self.refusal(), "no_access")
        self.assertEqual(await self.refusal("nobody@pc1"), "no_access")
        self.one.allow("pc2", "full")
        await until(lambda: self.one.link.config.peers["pc2"].access == "full" and self.one.link.runner)
        await self.two.link.act("Alice@pc1", prompt())
        self.assertEqual([(d["kind"], d["text"], d["name"]) for d in self.one.done], [("submit", "hello", "alice")])
        self.assertEqual(await self.refusal("nobody@pc1"), "no_such_agent")
        self.assertEqual(await self.refusal("alice@pc9"), "not_paired")
        self.assertEqual(await self.refusal("a/b@pc1"), "no_such_agent")
        self.assertEqual(await self.refusal(id="x"), "bad_request")
        with mock.patch("host.peer_link.PROTOCOL", 2):
            newer = self.two.client(self.one).request("POST", "/api/peer/agents/alice/act", dict(prompt(), protocol=1))
            with self.assertRaisesRegex(Refused, "outdated"):
                await newer
        self.one.link.reload = mock.AsyncMock()  # Taken back: at once, not when the host takes it up.
        self.one.allow("pc2", "mail")
        self.assertEqual(await self.refusal(), "no_access")
        self.assertEqual(len(self.one.done), 1)

    async def test_an_operation_is_done_once(self):
        await self.full()
        first = prompt()
        await self.two.link.act("alice@pc1", first)
        await self.two.link.act("alice@pc1", first)
        self.assertEqual(len(self.one.done), 1)
        self.assertEqual(await self.refusal(id=first["id"], text="another"), "bad_request")
        # Again while it is still being done, or after the caller gave up on it.
        go, begun = asyncio.Event(), []

        async def slow(label, asked):
            begun.append(asked)
            await go.wait()
            return "needs_answer"

        second = prompt()
        with mock.patch.object(self.one.link, "act_here", slow):
            gone = asyncio.create_task(self.two.link.act("alice@pc1", second))
            await until(lambda: begun)
            gone.cancel()
            again = asyncio.create_task(self.refusal(**second))
            await asyncio.sleep(0.2)
            go.set()
            self.assertEqual(await again, "needs_answer")
        self.assertEqual(await self.refusal(**second), "needs_answer")
        self.assertEqual(len(begun), 1)
        with mock.patch("host.peer_link.MAX_REMEMBERED", 2):
            for _ in range(5):
                await self.two.link.act("alice@pc1", prompt())
        self.assertLessEqual(len(self.one.link.operations), 3)

    async def test_whether_it_may_have_been_done(self):
        await self.full()
        with mock.patch.object(self.one.link, "act_here", side_effect=RuntimeError):
            self.assertEqual(await self.refusal(), "unknown")
        real = self.one.act

        async def hangs_up(label, asked):  # Done, but the answer is lost.
            await real(label, asked)
            for connection in list(self.one.link.runner.server.connections):
                connection.transport.abort()
            await asyncio.sleep(0.1)

        with mock.patch.object(self.one.link, "act_here", hangs_up):
            self.assertEqual(await self.refusal(), "unknown")
        self.assertEqual(len(self.one.done), 1)  # And it was not sent again.
        with mock.patch("host.peer_link.TIMEOUT", aiohttp.ClientTimeout(total=0.3)), \
                mock.patch.object(self.one.link, "act_here", lambda *_: asyncio.sleep(1)):
            self.assertEqual(await self.refusal(), "unknown")
        await self.one.stop()
        with mock.patch.object(PeerLink, "post_act", side_effect=web.HTTPNotFound):  # 1.6.0
            self.one.start()
            await until(lambda: self.one.link.runner)
            self.assertEqual(await self.refusal(), "outdated")
        await self.one.stop()
        self.assertEqual(await self.refusal(), "offline")

    def test_what_may_be_asked_for(self):
        self.assertEqual(operation(prompt(text="a\r\nb\x1b[201~\r\x03\tc\x9b"))["text"], "a\nb[201~\n\tc")
        for key in ("1", "y", "\r", "\x1b", "\x1b[A"):
            self.assertEqual(operation(prompt(kind="answer", key=key, seen="s"))["key"], key)
        self.assertEqual(set(operation(prompt(kind="interrupt", more="x"))), {"id", "kind"})
        for bad in (None, [], {}, prompt(id=5), prompt(id="short"), prompt(id="x" * 16 + "\n"), prompt(kind="exit"),
                    prompt(text=" \x1b"), prompt(text=5), prompt(text="x" * 65537), prompt(kind="answer", key="1"), prompt(kind="answer", key="1", seen=""),
                    *(prompt(kind="answer", key=key, seen="s") for key in ("1\r", "", "x", "\x03", "\x1b[Z", "\x1b[A\r", 1))):
            self.assertIsNone(operation(bad), bad)

    async def test_view_is_for_the_certificate_with_access(self):
        self.one.join(self.three.pair())
        with self.one.here():
            self.three.join(peers.encode(peers.load()))
        self.one.allow("pc3", "full")
        await self.connect()
        with self.assertRaisesRegex(Refused, "no_access"):
            await self.two.client(self.one).request("GET", "/api/peer/agents/alice/view")
        await self.three.client(self.one).request("GET", "/api/peer/agents/alice/view")

    def test_a_long_view_loses_its_oldest_messages(self):
        messages = [dict(role="user", text=f"{i} " + "あ" * 20_000) for i in range(120)]
        view = fit(dict(messages=messages, rows=["─" * 300] * 100), MAX_VIEW)
        self.assertLessEqual(len(json.dumps(view)), MAX_VIEW)
        self.assertGreater(len(json.dumps(view)), MAX_VIEW - 130_000)
        self.assertEqual(view["messages"], messages[-len(view["messages"]):])
        self.assertEqual(fit(dict(messages=messages[:2]), MAX_VIEW)["messages"], messages[:2])
        self.assertEqual(fit(dict(messages=messages[:2]), 100)["messages"], [])

    async def test_unpaired_pc_opens_no_port(self):
        self.three.pair()
        self.three.start()
        await asyncio.sleep(0.3)
        self.assertIsNone(self.three.link.runner)

    async def test_waits_for_its_port(self):
        with socket.socket() as taken:
            taken.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            taken.bind(("127.0.0.1", self.one.port))
            taken.listen()
            self.one.start()
            await asyncio.sleep(0.4)
            self.assertIsNone(self.one.link.runner)
            self.assertFalse(self.one.task.done())
        await until(lambda: self.one.link.runner)


@unittest.skipUnless(peers is not None, "needs aiohttp and cryptography")
class PairingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, pc: str, *args, code: int = 0) -> str:
        env = dict(os.environ, ORRERY_WIN_STATE=str(self.root / pc), ORRERY_HUB_DB=str(self.root / pc / "hub.db"))
        done = subprocess.run([sys.executable, str(WINDOWS / "hub" / "cli.py"), "peer", *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def test_command_line(self):
        self.assertIn("run 'peer pair'", self.cli("pc1", "status"))
        out = [self.cli(pc, "pair", "--label", pc, "--ip", "127.0.0.1", "--port", str(free_port()))
               for pc in ("pc1", "pc2")]
        code = out[1].strip().splitlines()[-1]
        mark = next(line.split()[-1] for line in out[1].splitlines() if line.startswith("Fingerprint"))
        self.assertNotIn("PRIVATE", str(peers.base64.urlsafe_b64decode(code[len(peers.CODE_PREFIX):] + "==")))
        self.cli("pc1", "join", code, code=1)  # Nobody confirmed the fingerprint.
        self.cli("pc1", "join", code, "--fingerprint", "0000", code=1)
        self.cli("pc1", "join", code[:-20], "--fingerprint", mark, code=1)
        self.assertIn("No other PC", self.cli("pc1", "status"))
        self.assertIn("Paired with pc2", self.cli("pc1", "join", code, "--fingerprint", mark))
        self.assertIn("NOT CONNECTED, it does not answer", self.cli("pc1", "status", code=1))
        self.cli("pc2", "join", code, "--fingerprint", mark, code=1)  # Its own code.
        self.assertEqual(self.cli("pc2", "pair").strip().splitlines()[-1], code)  # Unchanged when repeated.
        # Another port or name has to be joined again over there.
        for change in (("--port", str(free_port())), ("--label", "desk")):
            self.assertIn("join this code again on pc2", self.cli("pc1", "pair", *change))
        self.assertNotIn("again on pc2", self.cli("pc1", "pair"))
        identity = self.root / "pc1" / "peer-tls" / "identity.pem"
        identity.write_text("damaged")
        for action in ("status", "pair"):
            said = self.cli("pc1", action, code=1)
            self.assertIn("peer pair --renew", said)
            self.assertNotIn("Traceback", said)
        identity.unlink()
        self.assertNotIn("Traceback", self.cli("pc1", "status", code=1))
        self.cli("pc1", "remove", "pc2")
        self.cli("pc1", "remove", "pc2", code=1)

    def test_join_fails_before_asking_a_person(self):
        self.cli("pc2", "pair", "--label", "pc2", "--ip", "127.0.0.1")
        code = self.cli("pc2", "pair").strip().splitlines()[-1]
        said = self.cli("pc1", "join", code, code=1)
        self.assertIn("run 'peer pair' on this PC first", said)
        self.assertNotIn("Fingerprint", said)
        said = self.cli("pc2", "join", code, code=1)
        self.assertIn("own code", said)
        self.assertNotIn("Fingerprint", said)
        said = self.cli("pc2", "join", code=1)  # Nobody at the keyboard.
        self.assertIn("no pairing code was given", said)
        self.cli("pc1", "pair", "--label", "pc1", "--ip", "127.0.0.1")
        said = self.cli("pc1", "join", code, code=1)
        self.assertIn("not confirmed", said)
        self.assertNotIn("Traceback", said)

    def test_load_rejects_unusable_dates(self):
        with mock.patch.dict(os.environ, ORRERY_WIN_STATE=str(self.root)):
            config, _ = peers.pair("pc1", "127.0.0.1")
            for expires in ("soon", "2027-01-01T00:00:00", ""):  # The second has no time zone.
                config.expires = expires
                peers.save(config)
                with self.subTest(expires=expires), self.assertRaises(peers.PeerError):
                    peers.load()

    def test_failed_write_leaves_no_key_behind(self):
        path = self.root / "identity.pem"
        path.write_bytes(b"old")
        with mock.patch.object(peers.os, "replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            peers.write_atomic(path, b"secret")
        self.assertEqual([(p.name, p.read_bytes()) for p in self.root.iterdir()], [("identity.pem", b"old")])

    def test_rejects_unusable_addresses(self):
        with mock.patch.dict(os.environ, ORRERY_WIN_STATE=str(self.root)):
            for ip in ("0.0.0.0", "::", "example.com", "203.0.113.9", None):
                with self.subTest(ip=ip), self.assertRaises(peers.PeerError):
                    peers.pair("pc1", ip)

    def test_same_pc_under_a_new_name_replaces_the_old_one(self):
        one, two = Pc(self.root, "pc1"), Pc(self.root, "pc2")
        try:
            one.pair()
            one.join(two.pair())
            two.label = "laptop"
            code = two.pair()
            with one.here():
                self.assertEqual(peers.join(*peers.decode(code)), ["pc2"])
                self.assertEqual(list(peers.load().peers), ["laptop"])
        finally:
            one.hub.close()
            two.hub.close()


    def paired(self) -> Path:
        """pc1, joined with pc2; returns pc1's peers.json."""
        for pc in ("pc1", "pc2"):
            self.cli(pc, "pair", "--label", pc, "--ip", "127.0.0.1", "--port", str(free_port()))
        self.join_again()
        return self.root / "pc1" / "peers.json"

    def join_again(self, *pair) -> str:
        """pc1 joins pc2's code by --fingerprint, as a script would."""
        out = self.cli("pc2", "pair", *pair)
        mark = next(line.split()[-1] for line in out.splitlines() if line.startswith("Fingerprint"))
        return self.cli("pc1", "join", out.strip().splitlines()[-1], "--fingerprint", mark)

    def at_keyboard(self, answer: str, *args) -> tuple[int, str]:
        """Run a peer command on pc1 with a person answering its question."""
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        env = dict(ORRERY_WIN_STATE=str(self.root / "pc1"))
        with (mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdout", out),
              mock.patch.object(sys, "stderr", out), mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)),
              mock.patch("builtins.input", return_value=answer)):
            code = cli.main(["--db", str(self.root / "pc1" / "hub.db"), "peer", *args])
        return code, out.buffer.getvalue().decode("utf-8")

    def test_access_needs_a_person(self):
        path = self.paired()
        access = lambda: json.loads(path.read_text(encoding="utf-8"))["peers"]["pc2"]["access"]
        self.assertEqual(access(), "mail")
        self.assertIn("mail only", self.cli("pc1", "status", code=1))
        self.assertIn("not confirmed", self.cli("pc1", "access", "pc2", "full", code=1))  # Nobody there.
        self.assertEqual(self.at_keyboard("n", "access", "pc2", "full")[0], 1)
        self.assertEqual(access(), "mail")
        code, said = self.at_keyboard("y", "access", "PC2", "full")
        self.assertEqual((code, access()), (0, "full"))
        self.assertIn("run commands on this PC", said)
        self.assertIn("full access here", self.cli("pc1", "status", code=1))
        self.cli("pc1", "access", "pc2", "mail")  # Taking it back asks nothing.
        self.assertEqual(access(), "mail")
        self.cli("pc1", "access", "pc3", "mail", code=1)
        self.cli("pc1", "access", "pc2", "all", code=2)

    def test_log_of_operations(self):
        self.assertIn("No paired PC", self.cli("pc1", "log"))
        path = self.root / "pc1" / "peer_operations.jsonl"
        with mock.patch.object(operations, "MAX_FILE", 300):
            for i in range(5):
                operations.record(path, "pc2", dict(name="alice", kind="submit", text=f"no {i}\nあ"), "", "done")
        operations.record(path, "pc2", dict(name="alice", kind="submit", text="x" * 5000), "", "needs_answer")
        with path.open("a", encoding="utf-8") as file:
            file.write('{"cut o\n')
        operations.record(path, "pc2", dict(name="alice", kind="answer", key="\r"), "Delete it?\n> 1. Yes", "done")
        self.assertLess(len(path.read_text(encoding="utf-8")), 6000)
        said = self.cli("pc1", "log", "-n", "3")
        self.assertIn("pc2 -> alice  answer Enter: done\n    ? Delete it?\n    ? > 1. Yes", said.replace("\r\n", "\n"))
        self.assertIn("(5000 characters)", said)
        self.assertIn("no 4", said)
        self.assertNotIn("no 3", said)
        # A record must not move the cursor, change colours or ring.
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(dict(peer="p\x1b[2J", agent=None, kind="answer", key="\x1b[Z", result="done\x9b1m",
                                       question="a\x1b]0;title\x07b\n\rc", text=None)) + "\n")
        said = self.cli("pc1", "log", "-n", "1").replace("\r\n", "\n")
        self.assertEqual(said, "?  p[2J ->   answer [Z: done1m\n    ? a]0;titleb\n    ? \n    ? c\n")
        self.assertEqual(operations.recent(path, 0), [])
        with (mock.patch.object(operations, "MAX_FILE", 10),
              mock.patch.object(operations.os, "replace", side_effect=PermissionError)):  # Being read.
            operations.record(path, "pc2", dict(name="alice", kind="interrupt"), "", "done")
        self.assertEqual(operations.recent(path, 1)[0]["kind"], "interrupt")
        # Not being able to write it down must not break the host.
        with contextlib.redirect_stderr(io.StringIO()) as err:
            operations.record(self.root, "pc2", dict(name="alice", kind="interrupt"), "", "done")
        self.assertIn("not recorded", err.getvalue())

    def test_unclear_access_is_mail_only(self):
        path = self.paired()
        data = json.loads(path.read_text(encoding="utf-8"))
        for value in (None, "FULL", True, ["full"], "everything"):
            data["peers"]["pc2"]["access"] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(value=value):
                self.assertEqual(peers.load(path).peers["pc2"].access, "mail")
        del data["peers"]["pc2"]["access"]  # Written by an older version.
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(peers.load(path).peers["pc2"].access, "mail")

    def test_joining_again_keeps_the_access(self):
        path = self.paired()
        access = lambda: {label: peer.access for label, peer in peers.load(path).peers.items()}
        self.at_keyboard("y", "access", "pc2", "full")
        self.assertIn("keeps full access", self.join_again())
        self.join_again("--label", "laptop")  # The same certificate under a new name.
        self.assertEqual(access(), {"laptop": "full"})
        code = self.cli("pc2", "pair", "--renew").strip().splitlines()[-1]
        status, said = self.at_keyboard("y", "join", code)
        self.assertIn("keeps full access", said)
        self.assertEqual((status, access()), (0, {"laptop": "full"}))
        # A new certificate nobody looked at does not inherit it.
        said = self.join_again("--renew")
        self.assertNotIn("keeps full access", said)
        self.assertIn("will have mail only", said)
        self.assertEqual(access(), {"laptop": "mail"})
        self.assertNotIn("will have mail only", self.join_again())  # Nothing is lost this time.

    def test_a_pc_does_not_take_over_the_access_of_another(self):
        def peer(sha256, access="mail"):
            return peers.Peer("127.0.0.1", 1, "", sha256, "", access)

        config = peers.load(self.paired())
        config.peers = {"pc2": peer("a" * 64, "full"), "pc3": peer("b" * 64)}
        # pc3, known and mail only, joins under the name of pc2, even with a person confirming.
        self.assertEqual(peers.access_after_join(config, "pc2", peer("b" * 64), True), "mail")
        self.assertEqual(peers.access_after_join(config, "pc2", peer("a" * 64), False), "full")

    def test_access_change_is_noticed_within_one_clock_tick(self):
        path = self.paired()
        link = mock.Mock(files=[path])
        before, times = PeerLink.stamp(link), path.stat()
        with mock.patch.dict(os.environ, ORRERY_WIN_STATE=str(path.parent)):
            peers.set_access("pc2", "full")
            with self.assertRaises(peers.PeerError):
                peers.set_access("pc2", "all")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        self.assertNotEqual(PeerLink.stamp(link), before)


@unittest.skipUnless(sys.platform == "win32" and peers is not None, "needs Windows, aiohttp and cryptography")
class TwoHostsTest(unittest.IsolatedAsyncioTestCase):
    """Two whole hosts: mail sent on one types a notice into a real terminal on the other."""

    async def test_mail_wakes_an_agent_on_the_other_host(self):
        from host import portraits
        from host.server import MANAGER, SETTINGS, make_app

        def builder(program, name, **kwargs):
            return programs.Launch(argv=[sys.executable, "-u", "-c", ECHO], env=dict(os.environ))

        with tempfile.TemporaryDirectory() as tmp:
            pcs = [Pc(Path(tmp), "pc1"), Pc(Path(tmp), "pc2")]
            codes = [pc.pair() for pc in pcs]
            pcs[0].join(codes[1])
            pcs[1].join(codes[0])
            runners, apps, bases = [], [], []
            try:
                for pc, agent in zip(pcs, ("alice", "bob")):
                    port = free_port()
                    with pc.here():
                        app = make_app(port, str(pc.state / "hub.db"), builder=builder, check_agy=False,
                                       dispatcher=dict(interval=0.1, settle=0.2),
                                       peer_link=dict(tick=0.05, roster=0.5))
                        runner = web.AppRunner(app)
                        await runner.setup()
                        runners.append(runner)
                        apps.append(app)
                        bases.append(f"http://127.0.0.1:{port}")
                        await web.TCPSite(runner, "127.0.0.1", port).start()
                        app[MANAGER].create(agent, "claude", str(pc.state), start=True)
                    # The cockpit's port knows nothing of peer mail.
                    async with aiohttp.ClientSession() as http:
                        async with http.get(f"http://127.0.0.1:{port}/api/peer/agents") as answer:
                            self.assertEqual(answer.status, 404)
                await until(lambda: pcs[0].hub.known_peers())
                async with aiohttp.ClientSession() as http:  # What the graph is drawn from.
                    async def get(path):
                        async with http.get(bases[0] + path) as answer:
                            return answer.status, await answer.json() if path == "/api/state" else None

                    async def remote_agents():
                        return (await get("/api/state"))[1]["remote_agents"]

                    end = time.monotonic() + 15
                    while not (remote := await remote_agents()) and time.monotonic() < end:
                        await asyncio.sleep(0.1)
                    self.assertEqual(remote, [dict(name="bob@pc2", program="claude", peer="pc2", connected=True,
                                                   portrait=portraits.portrait_stem("bob"))])
                    self.assertEqual([a["name"] for a in (await get("/api/state"))[1]["agents"]], ["alice"])
                    self.assertEqual((await get("/api/state"))[1]["node"], "pc1")
                session = apps[1][MANAGER].sessions["bob"]
                await until(lambda: any("READY" in row for row in session.screen_rows()))
                talk = [dict(role="user", text="hello")]
                apps[1][MANAGER].get("bob").conversation = "11111111-1111-1111-1111-111111111111"
                pcs[1].allow("pc1", "full")
                # The listener reopens for the change. The old one answers a view already,
                # but what is asked of it next could be cut off.
                link = apps[1][SETTINGS]["link"]
                await until(lambda: link.config.peers["pc1"].access == "full" and link.runner)
                with (mock.patch("host.adapters.claude.ClaudeAdapter.transcript_path", return_value=Path(tmp)),
                      mock.patch("host.adapters.claude.ClaudeAdapter.read_history", return_value=talk) as read):
                    end = time.monotonic() + 15
                    async with aiohttp.ClientSession() as http:  # As the page asks for it.
                        while True:
                            async with http.get(bases[0] + "/api/remote/bob%40pc2/view") as answer:
                                view = await answer.json()
                                if answer.status == 200:
                                    break
                            self.assertEqual(answer.status, 502)
                            self.assertIn(view["error"], ("no_access", "offline", "untrusted"))
                            self.assertLess(time.monotonic(), end)
                            await asyncio.sleep(0.05)
                self.assertEqual((view["supported"], view["status"]), (True, "running"))
                self.assertEqual([m["text"] for m in view["messages"]], ["hello"])
                self.assertTrue(any("READY" in row for row in view["rows"]))
                # The host here reads it too, with a limit of its own, to find the model.
                self.assertIn(120, [call.kwargs["limit"] for call in read.call_args_list])
                self.assertNotIn(str(pcs[1].state), json.dumps(view))  # No paths.
                async with aiohttp.ClientSession(headers={"X-Orrery": "1"}) as http:
                    act = bases[0] + "/api/remote/bob%40pc2/act"
                    async with http.post(act, json=prompt(text="from afar")) as answer:
                        self.assertEqual(await answer.json(), dict(ok=True))
                    await until(lambda: any("GOT FROM AFAR" in row for row in session.screen_rows()))
                    async with http.post(act, json=prompt(kind="answer", key="1", seen="s")) as answer:
                        self.assertEqual((answer.status, await answer.json()), (502, dict(error="no_question")))
                    async with http.post(act, json=prompt(), headers={"X-Orrery": "0"}) as answer:
                        self.assertEqual(answer.status, 403)
                    # pc2 has it on record; pc1, which asked, has not.
                    self.assertEqual([(row["peer"], row["agent"], row["kind"], row["result"], row.get("text"))
                                      for row in operations.recent(pcs[1].state / "peer_operations.jsonl", 9)],
                                     [("pc1", "bob", "submit", "done", "from afar"),
                                      ("pc1", "bob", "answer", "no_question", None)])
                    self.assertFalse((pcs[0].state / "peer_operations.jsonl").exists())
                    # The other way pc2 has given nothing.
                    async with http.post(bases[1] + "/api/remote/alice%40pc1/act", json=prompt()) as answer:
                        self.assertEqual((await answer.json())["error"], "no_access")
                # Looking at an agent that never ran leaves no trace.
                apps[1][MANAGER].create("carol", "claude", str(pcs[1].state))
                before = apps[1][MANAGER].snapshot()
                view = await pcs[0].client(pcs[1]).request("GET", "/api/peer/agents/carol/view")
                self.assertEqual((view["rows"], view["status"], view["activity"]), ([], "stopped", "stopped"))
                self.assertEqual(apps[1][MANAGER].snapshot(), before)
                with self.assertRaisesRegex(NotDone, "not_running"):
                    await apps[0][SETTINGS]["link"].act("carol@pc2", prompt())
                self.assertNotIn("carol", apps[1][MANAGER].sessions)

                async def replaced(agent, limit):  # Removed and made anew while it was read.
                    apps[1][MANAGER].remove("carol")
                    apps[1][MANAGER].create("carol", "claude", str(pcs[1].state))
                    return dict(supported=True, messages=talk)

                with mock.patch("host.server.conversation", replaced), self.assertRaisesRegex(Refused, "no_such"):
                    await pcs[0].client(pcs[1]).request("GET", "/api/peer/agents/carol/view")
                session.hook("Stop")  # The stand-in has no prompt of its own to show it is idle.
                # As the agent's MCP server does: another connection to the same file.
                pcs[0].hub.send("alice", "bob@pc2", "wake up", "b")
                await until(lambda: any("alice@pc1" in row for row in session.screen_rows()), 30)
                self.assertEqual([m["sender"] for m in pcs[1].hub.inbox("bob")], ["alice@pc1"])
            finally:
                for runner in runners:
                    await runner.cleanup()
                for pc in pcs:
                    pc.hub.close()


if __name__ == "__main__":
    unittest.main()
