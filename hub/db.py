"""One SQLite file shared by every agent on this PC.

Each agent's MCP server process, the host and the CLI open the same file.
WAL lets readers run while one writer commits; every write is a short
BEGIN IMMEDIATE transaction, so concurrent senders queue instead of failing.

The tables follow ORRERY Mail's shape (agents / messages /
message_recipients) so the two read alike; ``board`` is the shared
whiteboard, an append-only log of posts per topic.

Agents on a paired PC (host/peers.py) are rows too, named ``bob@pc2`` with
``peer`` set. Mail to them is written here together with an ``outbox`` row;
only the host talks to the network (host/peer_link.py), and mail that
arrives comes in through ``receive``. Message and thread numbers stay local
to each PC; ``uid`` and ``thread_uid`` are what the two PCs share.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 2
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z")
PEER = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
UID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\Z")
TOPIC = re.compile(r"[^\x00-\x1f\x7f]{1,128}\Z")
IMPORTANCE = ("low", "normal", "high", "urgent")
MAX_SUBJECT = 200
MAX_BODY = 64 * 1024
MAX_RECIPIENTS = 16
POSTMASTER = "orrery-mail"  # Sends the notices about mail that could not be delivered.

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    program TEXT,
    cwd TEXT,
    created_ts TEXT NOT NULL,
    last_seen_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    sender_id INTEGER NOT NULL REFERENCES agents(id),
    thread_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    importance TEXT NOT NULL DEFAULT 'normal',
    body_md TEXT NOT NULL,
    created_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_recipients (
    message_id INTEGER NOT NULL REFERENCES messages(id),
    agent_id INTEGER NOT NULL REFERENCES agents(id),
    kind TEXT NOT NULL DEFAULT 'to',
    read_ts TEXT,
    notified_ts TEXT,
    PRIMARY KEY (message_id, agent_id)
);
CREATE INDEX IF NOT EXISTS recipients_unread
    ON message_recipients(agent_id, read_ts);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS board (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL,
    author_id INTEGER NOT NULL REFERENCES agents(id),
    text TEXT NOT NULL,
    created_ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS board_topic ON board(topic, id);
"""

# ``gone``: the PC was unpaired, or no longer lists the agent. The row stays, since old mail refers to it.
PEER_MAIL = """
ALTER TABLE agents ADD COLUMN peer TEXT;
ALTER TABLE agents ADD COLUMN gone INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN uid TEXT;
ALTER TABLE messages ADD COLUMN thread_uid TEXT;
ALTER TABLE messages ADD COLUMN origin_peer TEXT;
ALTER TABLE messages ADD COLUMN other_recipients TEXT;
CREATE UNIQUE INDEX messages_uid ON messages(uid);
CREATE INDEX messages_thread_uid ON messages(thread_uid);
CREATE TABLE outbox (
    message_id INTEGER NOT NULL REFERENCES messages(id),
    peer TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_ts TEXT,
    last_error TEXT,
    PRIMARY KEY (message_id, peer)
);
CREATE INDEX outbox_state ON outbox(state, peer, message_id);
"""
MIGRATIONS = {1: SCHEMA, 2: PEER_MAIL}  # Version -> what brings the version before it there.


class HubError(ValueError):
    """A request the hub refuses; the message is safe to show an agent."""


def default_path() -> Path:
    configured = os.environ.get("ORRERY_HUB_DB")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    return Path(base) / "orrery-win" / "hub.db"


def now(offset: float = 0.0) -> str:
    """UTC timestamp, ``offset`` seconds from now; such strings sort in time order."""
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def check_name(name: object) -> str:
    if not isinstance(name, str) or not NAME.match(name):
        raise HubError(
            f"invalid agent name {name!r}: start with a letter, then letters, "
            "digits, '_', '.' or '-' (up to 64)")
    return name


def check_peer(label: object) -> str:
    """A paired PC's name, in lower case."""
    lowered = label.lower() if isinstance(label, str) else ""
    if not PEER.match(lowered):
        raise HubError(f"invalid PC name {label!r}: use letters, digits and '-' (up to 63)")
    return lowered


def check_address(address: object) -> str:
    """``bob`` on this PC, or ``bob@pc2`` on a paired one."""
    if not isinstance(address, str) or "@" not in address:
        return check_name(address)
    name, _, peer = address.partition("@")
    return f"{check_name(name)}@{check_peer(peer)}"


def check_content(subject: object, body: object, importance: object) -> None:
    if not isinstance(subject, str) or not subject.strip():
        raise HubError("subject is required")
    if not isinstance(body, str):
        raise HubError("body must be text")
    if len(subject) > MAX_SUBJECT or len(body) > MAX_BODY:
        raise HubError(f"subject is limited to {MAX_SUBJECT} and body to {MAX_BODY} characters")
    if importance not in IMPORTANCE:
        raise HubError(f"importance must be one of {', '.join(IMPORTANCE)}")


class Hub:
    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path is not None else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None,
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._enable_wal()
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self.db.close()  # Or Windows keeps the file locked.
            raise HubError(f"hub.db schema {version} is newer than this code ({SCHEMA_VERSION})")
        if version < SCHEMA_VERSION:
            with self.write():
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if 0 < version < SCHEMA_VERSION:
                    self._backup(version)
                for step in range(version + 1, SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS[step].split(";"):
                        if statement.strip():
                            self.db.execute(statement)
                    self.db.execute(f"PRAGMA user_version={step}")

    def _backup(self, version: int) -> None:
        """Copy the file as it is before a migration: older code cannot open it after.

        Runs while this connection holds the write lock, so nothing can be
        committed between the copy and the migration. It needs a second
        connection: SQLite answers "busy" for as long as the source of a backup
        is itself in a write transaction, so self.db.backup() would never end.
        """
        target = self.path.with_name(f"{self.path.name}.v{version}.bak")
        if target.exists():
            return
        partial = target.with_name(target.name + ".tmp")
        partial.unlink(missing_ok=True)
        source, copy = sqlite3.connect(self.path, timeout=10), sqlite3.connect(partial)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()
        os.replace(partial, target)

    def _enable_wal(self) -> None:
        # Two processes opening a brand-new DB simultaneously can hit SQLITE_BUSY
        # immediately (without waiting for busy_timeout) while upgrading to WAL.
        for attempt in range(20):
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 19:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # Agents ---------------------------------------------------------------

    def register(self, name: str, *, program: str | None = None, cwd: str | None = None) -> int:
        """Create or refresh an agent; returns its id. The name is the address."""
        if check_name(name).lower() == POSTMASTER:
            raise HubError(f"the name {POSTMASTER} is reserved")
        ts = now()
        with self.write() as db:
            db.execute(
                "INSERT INTO agents(name, program, cwd, created_ts, last_seen_ts)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET last_seen_ts=excluded.last_seen_ts,"
                " program=COALESCE(excluded.program, agents.program),"
                " cwd=COALESCE(excluded.cwd, agents.cwd)",
                (name, program, cwd, ts, ts))
            return db.execute("SELECT id FROM agents WHERE name=?", (name,)).fetchone()[0]

    def agent_id(self, name: str) -> int | None:
        row = self.db.execute("SELECT id FROM agents WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def agents(self) -> list[dict]:
        """Everyone who can be written to, on this PC and on paired ones (``peer``)."""
        rows = self.db.execute(
            "SELECT a.name, a.program, a.cwd, a.last_seen_ts, a.peer,"
            " (SELECT count(*) FROM message_recipients r"
            "   WHERE r.agent_id=a.id AND r.read_ts IS NULL AND a.peer IS NULL) AS unread"
            " FROM agents a WHERE a.gone=0 AND a.name<>? ORDER BY a.name COLLATE NOCASE", (POSTMASTER,))
        return [dict(row) for row in rows]

    # Mail -----------------------------------------------------------------

    def send(self, sender: str, to, subject: str, body: str, *,
             importance: str = "normal", reply_to: int | None = None) -> dict:
        """Store a message. ``queued`` lists the recipients on other PCs: the
        host still has to deliver to them."""
        recipients = [to] if isinstance(to, str) else to
        if not isinstance(recipients, list) or not recipients:
            raise HubError("'to' must be an agent name or a list of names")
        if len(recipients) > MAX_RECIPIENTS:
            raise HubError(f"at most {MAX_RECIPIENTS} recipients")
        check_content(subject, body, importance)
        ids, peers, queued, unknown = {}, {}, [], []
        with self.write() as db:  # Names too: a PC must not be unpaired between looking up and queueing.
            sender_id = self.agent_id(check_name(sender))
            if sender_id is None:
                raise HubError(f"sender {sender!r} is not registered")
            for name in recipients:
                row = db.execute("SELECT id, peer FROM agents WHERE name=? AND gone=0 AND name<>?",
                                 (check_address(name), POSTMASTER)).fetchone()
                if row is None:
                    unknown.append(name)
                elif row["id"] not in ids:
                    ids[row["id"]] = name
                    if row["peer"]:
                        peers[row["peer"]] = True
                        queued.append(name)
            if unknown:
                known = ", ".join(a["name"] for a in self.agents()) or "(none)"
                raise HubError(f"unknown recipient(s): {', '.join(unknown)}. Known agents: {known}")
            thread = None
            if reply_to is not None:
                parent = db.execute("SELECT thread_id FROM messages WHERE id=?", (reply_to,)).fetchone()
                if parent is None:
                    raise HubError(f"message {reply_to} does not exist")
                thread = parent[0]
            message_id, thread = self._insert(db, sender_id, list(ids), subject, body, importance,
                                              thread=thread)
            db.executemany("INSERT INTO outbox(message_id, peer) VALUES (?, ?)",
                           [(message_id, peer) for peer in peers])
        return dict(id=message_id, thread_id=thread, to=list(ids.values()), queued=queued)

    def _insert(self, db, sender_id: int, recipient_ids: list[int], subject: str, body: str,
                importance: str, *, thread: str | None = None, thread_uid: str | None = None,
                uid: str | None = None, ts: str | None = None, origin: str | None = None,
                others: str | None = None) -> tuple[int, str]:
        """Add one message inside the caller's transaction; returns its id and thread id."""
        if thread is not None:
            thread_uid = self._thread_uid(db, thread)
        cursor = db.execute(
            "INSERT INTO messages(sender_id, thread_id, subject, importance, body_md, created_ts,"
            " uid, thread_uid, origin_peer, other_recipients) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sender_id, thread or "", subject.strip(), importance, body, ts or now(),
             uid or str(uuid.uuid4()), thread_uid or str(uuid.uuid4()), origin, others))
        message_id = cursor.lastrowid
        if thread is None:
            thread = str(message_id)
            db.execute("UPDATE messages SET thread_id=? WHERE id=?", (thread, message_id))
        db.executemany(
            "INSERT INTO message_recipients(message_id, agent_id, kind) VALUES (?, ?, 'to')",
            [(message_id, agent) for agent in recipient_ids])
        return message_id, thread

    @staticmethod
    def _thread_uid(db, thread: str) -> str:
        """The thread's shared id. Threads from before schema 2 get theirs when first needed."""
        row = db.execute("SELECT thread_uid FROM messages WHERE thread_id=? AND thread_uid IS NOT NULL"
                         " LIMIT 1", (thread,)).fetchone()
        thread_uid = row[0] if row else str(uuid.uuid4())
        db.execute("UPDATE messages SET thread_uid=? WHERE thread_id=? AND thread_uid IS NULL",
                   (thread_uid, thread))
        return thread_uid

    def _messages(self, where: str, params: tuple, limit: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT m.id, m.thread_id, m.subject, m.importance, m.body_md AS body,"
            " m.created_ts AS ts, s.name AS sender,"
            " (SELECT group_concat(a.name, ', ') FROM message_recipients r"
            "   JOIN agents a ON a.id=r.agent_id WHERE r.message_id=m.id)"
            "  || COALESCE(', ' || m.other_recipients, '') AS recipients"
            " FROM messages m JOIN agents s ON s.id=m.sender_id"
            f" WHERE {where} ORDER BY m.id LIMIT ?", (*params, limit))
        return [dict(row) for row in rows]

    def inbox(self, name: str, *, unread_only: bool = True, mark_read: bool = True,
              limit: int = 20) -> list[dict]:
        agent = self.agent_id(check_name(name))
        if agent is None:
            raise HubError(f"agent {name!r} is not registered")
        limit = max(1, min(int(limit), 100))
        unread = " AND r.read_ts IS NULL" if unread_only else ""
        messages = self._messages(
            "m.id IN (SELECT r.message_id FROM message_recipients r"
            f" WHERE r.agent_id=?{unread})", (agent,), limit)
        if mark_read and messages:
            with self.write() as db:
                db.executemany(
                    "UPDATE message_recipients SET read_ts=? WHERE message_id=? AND agent_id=?"
                    " AND read_ts IS NULL", [(now(), m["id"], agent) for m in messages])
        return messages

    def thread(self, thread_id: str, *, limit: int = 50) -> list[dict]:
        return self._messages("m.thread_id=?", (str(thread_id),), max(1, min(int(limit), 200)))

    def recent(self, *, limit: int = 50) -> list[dict]:
        """The latest messages across every agent, newest first, for the host's UI."""
        limit = max(1, min(int(limit), 200))
        rows = self.db.execute(
            "SELECT id FROM messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        if not rows:
            return []
        oldest = rows[-1][0]
        return list(reversed(self._messages("m.id>=?", (oldest,), limit)))

    def mail_among_us(self, asker: str, seconds: float, limit: int) -> list[dict]:
        """The latest mail between agents of this PC, oldest first, for the graph
        of the paired PC ``asker``: who wrote to whom, but not what.

        Without mail that ``asker`` got too: it has that already.
        """
        clock = datetime.now(timezone.utc)
        mails: dict[int, dict] = {}
        for row in self.db.execute(
                "SELECT m.id, m.subject, m.importance, m.created_ts, s.name AS sender, a.name AS recipient"
                " FROM (SELECT * FROM messages m WHERE m.created_ts>=?"
                "  AND m.id>(SELECT MAX(id) FROM messages)-1000"  # Not all there ever was.
                "  AND EXISTS (SELECT 1 FROM agents s WHERE s.id=m.sender_id AND s.peer IS NULL)"
                "  AND EXISTS (SELECT 1 FROM message_recipients r JOIN agents a ON a.id=r.agent_id"
                "   WHERE r.message_id=m.id AND a.peer IS NULL)"
                "  AND NOT EXISTS (SELECT 1 FROM message_recipients r JOIN agents a ON a.id=r.agent_id"
                "   WHERE r.message_id=m.id AND a.peer=?)"
                "  ORDER BY m.id DESC LIMIT ?) m"
                " JOIN agents s ON s.id=m.sender_id JOIN message_recipients r ON r.message_id=m.id"
                " JOIN agents a ON a.id=r.agent_id WHERE a.peer IS NULL ORDER BY m.id, r.rowid",
                (now(-seconds), asker, limit)):
            # As an age, not a time: the two PCs' clocks may differ.
            age = max(0.0, (clock - datetime.fromisoformat(row["created_ts"])).total_seconds())
            mails.setdefault(row["id"], {"id": row["id"], "from": row["sender"], "to": [], "age": age,
                                         "subject": row["subject"], "importance": row["importance"]})["to"].append(row["recipient"])
        return list(mails.values())

    def pending_notifications(self, renotify_before: str | None = None) -> list[dict]:
        """Unread mail nobody has been told about yet, for the host's dispatcher.

        With ``renotify_before`` (a timestamp like ``now()``), mail that was
        notified before then and is still unread comes too: the notice may
        have been lost, for example when the CLI failed to start its turn.
        """
        rows = self.db.execute(
            "SELECT r.message_id, a.name AS recipient, s.name AS sender, m.subject, m.importance,"
            " r.notified_ts"
            " FROM message_recipients r JOIN agents a ON a.id=r.agent_id"
            " JOIN messages m ON m.id=r.message_id JOIN agents s ON s.id=m.sender_id"
            " WHERE a.peer IS NULL AND r.read_ts IS NULL AND (r.notified_ts IS NULL OR r.notified_ts < ?)"
            " ORDER BY r.message_id", (renotify_before or "",))
        return [dict(row) for row in rows]

    def mark_notified(self, message_id: int, recipient: str) -> None:
        with self.write() as db:
            db.execute(
                "UPDATE message_recipients SET notified_ts=? WHERE message_id=?"
                " AND agent_id=(SELECT id FROM agents WHERE name=?)",
                (now(), message_id, recipient))

    # Mail between PCs -----------------------------------------------------

    @staticmethod
    def _register_remote(db, name: str, peer: str, program: object = None) -> int:
        address, ts = f"{check_name(name)}@{peer}", now()
        kind = re.sub(r"[^A-Za-z0-9_.-]+", "-", program)[:20] if isinstance(program, str) else None
        db.execute(
            "INSERT INTO agents(name, program, created_ts, last_seen_ts, peer) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET last_seen_ts=excluded.last_seen_ts, gone=0,"
            " program=COALESCE(excluded.program, agents.program)", (address, kind or None, ts, ts, peer))
        return db.execute("SELECT id FROM agents WHERE name=?", (address,)).fetchone()[0]

    def sync_remote(self, peer: str, agents: list[dict], *, complete_since: str | None = None) -> None:
        """Take over a paired PC's list of agents, so that they can be written to.

        Entries that make no sense are skipped. ``complete_since`` says that
        the list is complete, and when it was asked for: agents missing from
        it can no longer be written to, unless they were heard from after that.
        """
        peer, listed = check_peer(peer), set()
        with self.write() as db:
            for agent in agents:
                try:
                    name = check_name(agent.get("name") if isinstance(agent, dict) else None)
                except HubError:
                    continue
                listed.add(self._register_remote(db, name, peer, agent.get("program")))
            if complete_since is not None:
                for (agent_id,) in db.execute(
                        "SELECT id FROM agents WHERE peer=? AND gone=0 AND last_seen_ts<?",
                        (peer, complete_since)).fetchall():
                    if agent_id not in listed:
                        db.execute("UPDATE agents SET gone=1 WHERE id=?", (agent_id,))

    def receive(self, peer: str, mail: dict) -> dict:
        """Store one message a paired PC delivered. ``peer`` is who the
        certificate says it is, never what the message claims.

        The same ``uid`` again is a repeat whose answer got lost: it is not
        stored twice, and gets the same answer.
        """
        peer = check_peer(peer)
        uid, thread_uid, ts = mail.get("uid"), mail.get("thread_uid"), mail.get("ts")
        if not all(isinstance(v, str) and UID.match(v) for v in (uid, thread_uid)):
            raise HubError("uid and thread_uid must be UUIDs")
        if not isinstance(ts, str) or not TIMESTAMP.match(ts):
            raise HubError("ts must be a UTC timestamp")
        try:
            datetime.fromisoformat(ts)
        except ValueError as exc:
            raise HubError("ts is not a real date and time") from exc
        subject, body, importance = mail.get("subject"), mail.get("body"), mail.get("importance")
        check_content(subject, body, importance)
        sender, to, others = check_name(mail.get("from")), mail.get("to"), mail.get("others")
        others = [] if others is None else others
        if not isinstance(to, list) or not 0 < len(to) <= MAX_RECIPIENTS:
            raise HubError(f"'to' must list 1-{MAX_RECIPIENTS} names")
        if not isinstance(others, list) or len(others) > MAX_RECIPIENTS:
            raise HubError(f"'others' must list at most {MAX_RECIPIENTS} names")
        to, others = [check_name(n) for n in to], [check_address(n) for n in others]
        with self.write() as db:
            known = db.execute("SELECT id, origin_peer FROM messages WHERE uid=?", (uid,)).fetchone()
            if known is not None and known["origin_peer"] != peer:
                raise HubError("this uid belongs to another message")
            ids, unknown = {}, []
            for name in to:
                row = db.execute("SELECT id FROM agents WHERE name=? AND peer IS NULL AND name<>?",
                                 (name, POSTMASTER)).fetchone()
                if row is not None and known is not None:  # A repeat: who got it the first time?
                    row = db.execute("SELECT agent_id FROM message_recipients WHERE message_id=?"
                                     " AND agent_id=?", (known["id"], row[0])).fetchone()
                if row is None:
                    unknown.append(name)
                else:
                    ids[row[0]] = name
            if known is None and ids:
                thread = db.execute("SELECT thread_id FROM messages WHERE thread_uid=? LIMIT 1",
                                    (thread_uid,)).fetchone()
                self._insert(db, self._register_remote(db, sender, peer, mail.get("program")), list(ids),
                             subject, body, importance, thread=thread[0] if thread else None,
                             thread_uid=thread_uid, uid=uid, ts=ts, origin=peer,
                             others=", ".join(others) or None)
        return dict(accepted=list(ids.values()), unknown=unknown)

    def outbox_due(self, peer: str) -> list[int]:
        """Messages to deliver to ``peer`` now, oldest first."""
        return [row[0] for row in self.db.execute(
            "SELECT message_id FROM outbox WHERE state='pending' AND peer=?"
            " AND (next_try_ts IS NULL OR next_try_ts<=?) ORDER BY message_id", (peer, now()))]

    def outbox_mail(self, message_id: int, peer: str, label: str) -> dict:
        """What ``peer`` is sent. ``label`` is this PC's name, for the recipients
        who are here: over there their address is ``name@label``."""
        row = self.db.execute(
            "SELECT m.*, s.name AS sender, s.program FROM messages m JOIN agents s ON s.id=m.sender_id"
            " WHERE m.id=?", (message_id,)).fetchone()
        thread_uid = row["thread_uid"]
        if thread_uid is None:
            with self.write() as db:
                thread_uid = self._thread_uid(db, row["thread_id"])
        to, others = [], []
        for name, where in self.db.execute(
                "SELECT a.name, a.peer FROM message_recipients r JOIN agents a ON a.id=r.agent_id"
                " WHERE r.message_id=? ORDER BY r.rowid", (message_id,)):
            if where == peer:
                to.append(name.partition("@")[0])
            else:
                others.append(name if where else f"{name}@{label}")
        return {"uid": row["uid"], "thread_uid": thread_uid, "from": row["sender"],
                "program": row["program"], "to": to, "others": others, "subject": row["subject"],
                "body": row["body_md"], "importance": row["importance"], "ts": row["created_ts"]}

    def outbox_retry(self, peer: str, error: str, delay: float, message_id: int | None = None) -> None:
        """Try again after ``delay`` seconds: one message, or everything waiting for ``peer``.

        ``attempts`` counts only the former: that ``peer`` was off says nothing about a message.
        """
        only, params = ("", ()) if message_id is None else (" AND message_id=?", (message_id,))
        with self.write() as db:
            db.execute("UPDATE outbox SET attempts=attempts+?, next_try_ts=?, last_error=?"
                       " WHERE state='pending' AND peer=?" + only,
                       (int(message_id is not None), now(delay), error, peer, *params))

    def outbox_attempts(self, message_id: int, peer: str) -> int:
        """How often this one message failed at ``peer``."""
        row = self.db.execute("SELECT attempts FROM outbox WHERE message_id=? AND peer=?",
                              (message_id, peer)).fetchone()
        return row[0] if row else 0

    def outbox_wake(self, peer: str) -> None:
        """``peer`` answers again: do not sit out the delays."""
        with self.write() as db:
            db.execute("UPDATE outbox SET next_try_ts=NULL WHERE state='pending' AND peer=?", (peer,))

    def outbox_done(self, message_id: int, peer: str, *, unknown: list[str] | tuple = ()) -> None:
        """Delivered, except to the names ``peer`` does not know: the sender is told about those."""
        with self.write() as db:
            if self._close(db, message_id, peer, "delivered", None) and unknown:
                self._bounce(db, message_id, [f"{name}@{peer}" for name in unknown],
                             f"{peer} has no agent of that name.")

    def outbox_fail(self, message_id: int, peer: str, reason: str) -> None:
        """Give up on a message and tell its sender."""
        with self.write() as db:
            self._fail(db, message_id, peer, reason)

    def _fail(self, db, message_id: int, peer: str, reason: str) -> None:
        if self._close(db, message_id, peer, "failed", reason):
            names = [row[0] for row in db.execute(
                "SELECT a.name FROM message_recipients r JOIN agents a ON a.id=r.agent_id"
                " WHERE r.message_id=? AND a.peer=?", (message_id, peer))]
            self._bounce(db, message_id, names, reason)

    def outbox_expire(self, max_age: float) -> int:
        """Give up on mail that has waited longer than ``max_age`` seconds."""
        rows = self.db.execute(
            "SELECT o.message_id, o.peer, o.last_error FROM outbox o JOIN messages m ON m.id=o.message_id"
            " WHERE o.state='pending' AND m.created_ts<?", (now(-max_age),)).fetchall()
        for row in rows:
            self.outbox_fail(row["message_id"], row["peer"],
                             f"{row['peer']} could not be reached in time"
                             + (f" ({row['last_error']})." if row["last_error"] else "."))
        return len(rows)

    def outbox_summary(self) -> dict[str, dict]:
        """Per PC: how much mail waits, and why."""
        return {row["peer"]: dict(pending=row["pending"], last_error=row["last_error"])
                for row in self.db.execute(
                    "SELECT peer, count(*) AS pending, max(last_error) AS last_error"
                    " FROM outbox WHERE state='pending' GROUP BY peer")}

    def known_peers(self) -> list[str]:
        """The PCs whose agents can be written to."""
        return [row[0] for row in self.db.execute(
            "SELECT DISTINCT peer FROM agents WHERE peer IS NOT NULL AND gone=0 ORDER BY peer")]

    def forget_peer(self, peer: str) -> None:
        """``peer`` was unpaired: its agents can no longer be written to."""
        with self.write() as db:  # At once, so that no mail is queued in between.
            db.execute("UPDATE agents SET gone=1 WHERE peer=?", (peer,))
            for (message_id,) in db.execute(
                    "SELECT message_id FROM outbox WHERE state='pending' AND peer=?", (peer,)).fetchall():
                self._fail(db, message_id, peer, f"{peer} is no longer paired with this PC.")

    @staticmethod
    def _close(db, message_id: int, peer: str, state: str, error: str | None) -> bool:
        return db.execute(
            "UPDATE outbox SET state=?, last_error=?, next_try_ts=NULL"
            " WHERE message_id=? AND peer=? AND state='pending'",
            (state, error, message_id, peer)).rowcount == 1

    def _bounce(self, db, message_id: int, names: list[str], reason: str) -> None:
        ts = now()
        db.execute("INSERT INTO agents(name, program, created_ts, last_seen_ts) VALUES (?, 'system', ?, ?)"
                   " ON CONFLICT(name) DO UPDATE SET last_seen_ts=excluded.last_seen_ts",
                   (POSTMASTER, ts, ts))
        postmaster = db.execute("SELECT id FROM agents WHERE name=?", (POSTMASTER,)).fetchone()[0]
        mail = db.execute("SELECT sender_id, thread_id, subject FROM messages WHERE id=?",
                          (message_id,)).fetchone()
        self._insert(db, postmaster, [mail["sender_id"]], f"Not delivered: {mail['subject']}"[:MAX_SUBJECT],
                     f"Message {message_id} was not delivered to {', '.join(names)}: {reason}\n\n"
                     "This is an automatic notice; do not answer it.", "normal", thread=mail["thread_id"])

    # Board ----------------------------------------------------------------

    def board_write(self, author: str, topic: str, text: str) -> dict:
        if not isinstance(topic, str) or not TOPIC.match(topic.strip() or "\0"):
            raise HubError("topic must be 1-128 printable characters")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_BODY:
            raise HubError(f"text must be 1-{MAX_BODY} characters")
        author_id = self.agent_id(check_name(author))
        if author_id is None:
            raise HubError(f"agent {author!r} is not registered")
        with self.write() as db:
            cursor = db.execute(
                "INSERT INTO board(topic, author_id, text, created_ts) VALUES (?, ?, ?, ?)",
                (topic.strip(), author_id, text, now()))
        return dict(id=cursor.lastrowid, topic=topic.strip())

    def board_read(self, topic: str | None = None, *, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        if topic is None:
            rows = self.db.execute(
                "SELECT topic, count(*) AS posts, max(created_ts) AS last_ts FROM board"
                " GROUP BY topic ORDER BY max(id) DESC LIMIT ?", (limit,))
            return [dict(row) for row in rows]
        rows = self.db.execute(
            "SELECT * FROM (SELECT b.id, b.topic, a.name AS author, b.text, b.created_ts AS ts"
            " FROM board b JOIN agents a ON a.id=b.author_id WHERE b.topic=?"
            " ORDER BY b.id DESC LIMIT ?) ORDER BY id", (topic.strip(), limit))
        return [dict(row) for row in rows]
