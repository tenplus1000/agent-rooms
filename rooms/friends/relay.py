"""Ciphertext queue. Bind to loopback only, behind a TLS terminator when deployed."""
from contextlib import closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit

DAY = 86400
HOST = "127.0.0.1"


class Denied(ValueError):
    """Not a member of this host, no longer authorized, or not the owner."""


class Full(ValueError):
    """A permanent rejection, not a network outage."""


class Unsent(ConnectionError):
    """No connection was made, so the relay cannot have seen this request."""


# Owner actions that leave the relay as after a single call when repeated: a read, a join
# by the same member with the same ticket, and marking the same member active.
REPEATABLE = {"list", "join", "activate"}
# These refuse a second call. Their fresh key has not been shared with anyone yet, so
# dropping whatever the first one may have left is safe and lets it run again.
UNDO = {"create": "close", "ticket": "withdraw"}


def token():
    return secrets.token_hex(32)


def valid(key):
    return isinstance(key, str) and bool(re.fullmatch("[0-9a-f]{64}", key))


def fingerprint(key):
    if not valid(key):
        raise ValueError("invalid token")
    return hashlib.sha256(key.encode()).hexdigest()


def capacity(n):
    if type(n) is not int or not 0 <= n <= 1000:
        raise ValueError("invalid capacity")
    return n


class Queue:
    def __init__(self, path, now=time.time):
        self.path, self.now = path, now
        self.lock = threading.Lock()
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS boxes(
                    owner TEXT PRIMARY KEY, writer TEXT UNIQUE, expires INTEGER, used TEXT,
                    window INTEGER, count INTEGER, free INTEGER, member TEXT);
                CREATE TABLE IF NOT EXISTS members(
                    id TEXT PRIMARY KEY, parent TEXT, auth TEXT UNIQUE, name TEXT, revoked INTEGER, active INTEGER);
                CREATE TABLE IF NOT EXISTS tickets(
                    hash TEXT PRIMARY KEY, member TEXT, expires INTEGER, redeemed TEXT);
                CREATE TABLE IF NOT EXISTS mail(
                    owner TEXT, id TEXT, expires INTEGER, body TEXT, slot INTEGER, PRIMARY KEY(owner,id));
                CREATE TABLE IF NOT EXISTS seen(owner TEXT, id TEXT, expires INTEGER, PRIMARY KEY(owner,id));
            """)

    def purge(self):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            for table in ("mail", "boxes", "seen", "tickets"):
                db.execute(f"DELETE FROM {table} WHERE expires>0 AND expires<=?", (int(self.now()),))

    def bootstrap(self, owner):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO members VALUES('owner',NULL,?,'owner',0,1)", (fingerprint(owner),))
            if not db.execute("SELECT 1 FROM members WHERE id='owner' AND auth=?", (fingerprint(owner),)).fetchone():
                raise ValueError("Wrong owner key for this database")

    @staticmethod
    def _join(db, auth, key, name, now):
        # An unregistered core supplies its own new high-entropy credential. The ticket
        # only grants membership here. It is never the credential of the inviter.
        ticket = db.execute("""SELECT t.member,t.redeemed FROM tickets t JOIN members m ON t.member=m.id
                               WHERE hash=? AND expires>? AND m.revoked=0""", (key, now)).fetchone()
        if not ticket or not isinstance(name, str) or not name.strip() or len(name) > 60:
            raise Denied()
        existing = db.execute("SELECT id,revoked FROM members WHERE auth=?", (auth,)).fetchone()
        if existing and existing[1]:
            raise Denied()
        mid = existing[0] if existing else token()
        if ticket[1] and ticket[1] != mid:
            raise Denied()
        if not existing:
            if db.execute("SELECT count(*) FROM members").fetchone()[0] >= 2048:
                raise ValueError("host full")
            db.execute("INSERT INTO members VALUES(?,?,?,?,0,0)", (mid, ticket[0], auth, name))
        db.execute("UPDATE tickets SET redeemed=? WHERE hash=?", (mid, key))
        return mid

    @staticmethod
    def _revoke(db, target, cascade):
        if not valid(target) or type(cascade) is not bool:
            raise Denied()
        row = db.execute("SELECT parent FROM members WHERE id=? AND revoked=0", (target,)).fetchone()
        if not row:
            raise Denied()
        if not cascade:
            db.execute("UPDATE members SET parent=? WHERE parent=?", (row[0], target))
        rows = db.execute("""WITH RECURSIVE subtree(id) AS (SELECT ? UNION ALL
                             SELECT members.id FROM members JOIN subtree ON members.parent=subtree.id)
                             SELECT id FROM subtree""", (target,)).fetchall()
        for (mid,) in rows:
            db.execute("UPDATE members SET revoked=1 WHERE id=?", (mid,))
            db.execute("DELETE FROM tickets WHERE member=?", (mid,))
            for table in ("mail", "seen"):
                db.execute(f"DELETE FROM {table} WHERE owner IN (SELECT owner FROM boxes WHERE member=?)", (mid,))
            db.execute("DELETE FROM boxes WHERE member=?", (mid,))
        return len(rows)

    def call(self, credential, op, key, **args):
        now = int(self.now())
        if not valid(credential):
            raise Denied()
        auth, who = fingerprint(key), fingerprint(credential)
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            if op == "join":
                return self._join(db, who, auth, args["name"], now)
            row = db.execute("SELECT id,active FROM members WHERE auth=? AND revoked=0", (who,)).fetchone()
            if not row:
                raise Denied()
            member = row[0]
            if op == "activate":
                link = db.execute("SELECT redeemed FROM tickets WHERE hash=? AND member=? AND expires>?",
                                  (auth, member, now)).fetchone()
                if not link or not link[0] or not row[1]:
                    raise Denied()
                db.execute("UPDATE members SET active=1 WHERE id=? AND revoked=0", (link[0],))
                return True
            if not row[1]:
                # Before sponsor confirmation only permit the pairing handshake.
                if not db.execute("SELECT 1 FROM tickets WHERE redeemed=? AND expires>?", (member, now)).fetchone():
                    raise Denied()
                if op not in ("create", "put", "get", "ack", "close") or args.get("slot"):
                    raise Denied()
                if op == "create" and db.execute("SELECT count(*) FROM boxes WHERE member=?", (member,)).fetchone()[0]:
                    raise Denied()
            if op == "membership":
                return member
            if op in ("list", "revoke"):
                if member != "owner":
                    raise Denied()
                if op == "list":
                    return [dict(id=i,parent=p,name=n,revoked=bool(r),active=bool(a))
                            for i,p,n,r,a in db.execute("SELECT id,parent,name,revoked,active FROM members ORDER BY rowid")]
                return self._revoke(db, key, args.get("cascade", True))
            if op == "ticket":
                if db.execute("SELECT count(*) FROM tickets WHERE member=?", (member,)).fetchone()[0] >= 128:
                    raise ValueError("too many invitations")
                db.execute("INSERT INTO tickets VALUES(?,?,?,NULL)", (auth, member, now + DAY))
                return True
            if op == "withdraw":
                db.execute("DELETE FROM tickets WHERE hash=? AND member=?", (auth, member))
                return True
            if op == "create":
                if db.execute("SELECT count(*) FROM boxes").fetchone()[0] >= 1024:
                    raise ValueError("full")
                expiry = now + DAY if args.get("once") else 0
                db.execute("INSERT INTO boxes VALUES(?,?,?,NULL,?,0,?,?)",
                           (auth, fingerprint(args["writer"]), expiry, now, capacity(args.get("free", 5)), member))
                return True
            if op == "put":
                row = db.execute("SELECT * FROM boxes WHERE writer=?", (auth,)).fetchone()
                if not row or (row[2] and row[2] <= now):
                    raise ValueError("closed")
                owner, _, limit, used, start, count, free, _ = row
                body, expiry, slot = args["body"], args["expires"], args["slot"]
                if (not isinstance(body, str) or not re.fullmatch(r"[A-Za-z0-9_=-]{64,24576}", body)
                        or type(expiry) is not int or not now < expiry <= now + DAY or type(slot) is not bool):
                    raise ValueError("bad packet")
                mid = hashlib.sha256(body.encode()).hexdigest()
                if used and used != mid:
                    raise ValueError("used")
                if used or db.execute("SELECT 1 FROM seen WHERE owner=? AND id=?", (owner, mid)).fetchone():
                    return True
                # free excludes items stored at the receiver. Reserve in-flight letters atomically too.
                total, queued = db.execute("SELECT count(*),coalesce(sum(slot),0) FROM mail WHERE owner=? AND expires>?",
                                           (owner, now)).fetchone()
                if slot and queued >= free:
                    raise Full()
                if now - start >= 60:
                    start, count = now, 0
                if count >= 120 or total - queued >= 64:
                    raise ValueError("throttled")
                db.execute("INSERT INTO mail VALUES(?,?,?,?,?)", (owner, mid, min(expiry, limit or expiry), body, slot))
                db.execute("INSERT INTO seen VALUES(?,?,?)", (owner, mid, expiry))
                db.execute("UPDATE boxes SET used=?,window=?,count=? WHERE owner=?",
                           (mid if limit else None, start, count + 1, owner))
                return True
            owned = db.execute("SELECT member FROM boxes WHERE owner=?", (auth,)).fetchone()
            if owned and owned[0] != member:
                raise Denied()
            if op == "close":
                # Tickets belong to the sponsor and are still needed for activation.
                for table in ("mail", "boxes", "seen"):
                    db.execute(f"DELETE FROM {table} WHERE owner=?", (auth,))
                return True
            if not db.execute("SELECT 1 FROM boxes WHERE owner=? AND (expires=0 OR expires>?)", (auth, now)).fetchone():
                raise ValueError("unknown mailbox")
            if op == "get":
                if "free" in args:
                    db.execute("UPDATE boxes SET free=? WHERE owner=? AND free!=?",
                               (capacity(args["free"]), auth, args["free"]))
                return db.execute("SELECT id,body,slot FROM mail WHERE owner=? AND expires>? ORDER BY rowid LIMIT 12",
                                  (auth, now)).fetchall()
            if op == "ack":
                db.execute("DELETE FROM mail WHERE owner=? AND id=?", (auth, args["id"]))
                db.execute("UPDATE boxes SET free=? WHERE owner=?", (capacity(args["free"]), auth))
                return True
            raise ValueError("bad operation")


def server(queue, *, registration, port=0):
    queue.bootstrap(registration)
    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", 0))
                if self.path != "/v1" or not 0 < size <= 32768 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                args = json.loads(self.rfile.read(size))
                if not isinstance(args, dict):
                    raise ValueError
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    raise Denied()
                result = queue.call(auth[7:], **args)
                status, data = 200, json.dumps(result).encode()
            except Denied:
                status, data = 403, b"false"
            except Full:
                status, data = 409, b"false"
            except (ValueError, KeyError, TypeError, RecursionError, sqlite3.Error):
                status, data = 400, b"false"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            try:
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                # The requesting core disconnected after processing. A repeated
                # put of the same envelope is deduplicated by its digest.
                self.close_connection = True

    return ThreadingHTTPServer((HOST, port), Handler)


class Client:
    """One fixed endpoint: the local configuration, or the first invitation the owner accepted. Never follow redirects."""
    def __init__(self, port, *, origin=None, registration=None):
        self.host, self.port, self.registration = HOST, int(port), registration
        self.origin = f"http://{HOST}:{self.port}"
        self.connection = http.client.HTTPConnection
        if origin is not None:
            url = urlsplit(origin)
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.path or url.query or url.fragment):
                raise ValueError("expected an HTTPS origin")
            self.host, self.port, self.origin = url.hostname, url.port or 443, origin
            self.connection = http.client.HTTPSConnection

    def call(self, op, key, **args):
        headers = {"Content-Type": "application/json"}
        if self.registration:
            headers["Authorization"] = "Bearer " + self.registration
        with closing(self.connection(self.host, self.port, timeout=2)) as conn:
            try:
                conn.connect()
            except OSError as exc:
                raise Unsent("relay unreachable") from exc
            conn.request("POST", "/v1", json.dumps(dict(op=op, key=key, **args)), headers)
            res = conn.getresponse()
            if res.status == 403:
                raise Denied("沒有中繼使用權或已被撤銷")
            if res.status == 409:
                raise Full()
            if res.status != 200:
                raise ValueError("relay refused")
            return json.loads(res.read(400000))

    def ask(self, op, key, **args):
        """For an owner's action, which has no later tick to retry it. Never applies it twice.

        A revoke whose answer was lost is not repeated: the second one would be denied
        and read as if the owner had lost access."""
        try:
            return self.call(op, key, **args)
        except (OSError, http.client.HTTPException) as exc:
            sent = not isinstance(exc, Unsent)
            if sent and op not in REPEATABLE and op not in UNDO:
                raise
        time.sleep(.3)
        if sent and op in UNDO:
            self.call(UNDO[op], key)
        return self.call(op, key, **args)


if __name__ == "__main__":
    os.umask(0o077)
    registration = os.environ.get("FRIENDS_REGISTRATION")
    if os.environ.get("FRIENDS_OWNER_FILE"):
        with open(os.environ["FRIENDS_OWNER_FILE"], encoding="ascii") as fp:
            registration = fp.read().strip()
    if not valid(registration):
        raise SystemExit("Set FRIENDS_REGISTRATION to a random 64-character lowercase hex secret")
    queue = Queue(os.environ.get("FRIENDS_DB", "relay.db"))
    queue.purge()

    def janitor():
        while True:
            time.sleep(30)
            queue.purge()

    threading.Thread(target=janitor, daemon=True).start()
    with server(queue, port=int(os.environ.get("FRIENDS_PORT", "8788")), registration=registration) as listener:
        listener.serve_forever()
