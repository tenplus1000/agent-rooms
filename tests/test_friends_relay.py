"""Standalone relay tests. Python standard library only, including macOS."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import unittest

from rooms.friends import relay
from tests.friends_tmp import temporary_store


class Tree(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(temporary_store()))
        self.time = 100000
        queue = relay.Queue(root / "queue.db", lambda: self.time)
        secret = relay.token()
        server = self.enterContext(relay.server(queue, registration=secret))
        self.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, args=(.02,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.owner = relay.Client(self.port, registration=secret)

    def member(self, inviter, name):
        child = relay.Client(self.port, registration=relay.token())
        ticket = relay.token()
        inviter.call("ticket",ticket)
        mid = child.call("join", ticket, name=name)
        with self.assertRaises(relay.Denied):
            child.call("ticket",relay.token())
        inviter.call("activate",ticket)
        return child,mid

    def test_one_host_one_chain(self):
        parent,pid = self.member(self.owner,"parent")
        child,cid = self.member(parent,"child")
        outsider = relay.Client(self.port, registration=relay.token())
        for op in ("ticket","list","revoke","create","get","put","close","join"):
            with self.subTest(op=op), self.assertRaises(relay.Denied):
                outsider.call(op,relay.token(),name="stranger")
        for op in ("list","revoke"):
            with self.assertRaises(relay.Denied):
                parent.call(op,cid)
        rows = self.owner.call("list",relay.token())
        self.assertEqual([m["parent"] for m in rows],[None,"owner",pid])
        self.assertNotIn(parent.registration,str(rows))
        read,write,ticket = relay.token(),relay.token(),relay.token()
        child.call("create",read,writer=write)
        parent.call("ticket",ticket)
        with self.assertRaises(relay.Denied):
            parent.call("get",read)
        self.assertEqual(self.owner.call("revoke",pid),2)
        with self.assertRaises(relay.Denied):
            child.call("get",read)
        with self.assertRaises(relay.Denied):
            outsider.call("join",ticket,name="late")
        with self.assertRaises(ValueError):
            self.owner.call("put",write,body="a"*80,slot=True,expires=self.time+5)

    def test_non_cascade_reparents_descendants(self):
        parent,pid = self.member(self.owner,"parent")
        child,cid = self.member(parent,"child")
        self.assertEqual(self.owner.call("revoke",pid,cascade=False),1)
        self.assertEqual(child.call("membership",relay.token()),cid)
        self.assertEqual(self.owner.call("list",relay.token())[-1]["parent"],"owner")

    def test_atomic_one_time_link_and_capacity(self):
        ticket = relay.token()
        self.owner.call("ticket",ticket)
        def join(n):
            try:
                return relay.Client(self.port,registration=relay.token()).call("join",ticket,name=str(n))
            except relay.Denied:
                return None
        read,write = relay.token(),relay.token()
        self.owner.call("create",read,writer=write,free=2)
        def put(n):
            try:
                return self.owner.call("put",write,body=str(n)*90,expires=self.time+20,slot=True)
            except relay.Full:
                return False
        with ThreadPoolExecutor(4) as workers:
            self.assertEqual(sum(bool(mid) for mid in workers.map(join,range(4))),1)
            self.assertEqual(sum(workers.map(put,range(4))),2)
        self.assertEqual(len(self.owner.call("get",read)),2)
        self.time += 21
        self.assertEqual(self.owner.call("get",read),[])
