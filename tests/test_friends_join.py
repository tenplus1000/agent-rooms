"""A core nobody configured pastes an invitation and uses the inviter's relay. Real HTTPS client, disposable data."""
import ctypes.util
import http.client
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from rooms import server
from rooms.core import USER, Core, RoomError
from rooms.friends import relay, turn
from tests import test_friends as friends
from tests.friends_tmp import temporary_store

SODIUM = ctypes.util.find_library("sodium")
if SODIUM:
    from rooms.friends import envelope as wire, lab, service
    from rooms.friends.inbox import OTHER_RELAY, USED
    from tests.friends_https import https_relay


@unittest.skipUnless(SODIUM, "libsodium is optional outside the friends mailbox")
class Join(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(temporary_store()))
        self.enterContext(patch.object(service, "sync_loop"))      # tests pump both sides themselves
        self.addCleanup(service.accounts.clear)
        secret = relay.token()
        self.origin = self.enterContext(https_relay(self.root, secret))
        self.owner = self.core("owner", "管家")
        folder = self.owner.data / "friends"
        folder.mkdir()
        (folder / "owner.key").write_text(secret)
        turn.write(folder / "config.json", dict(name="小安", origin=self.origin))
        service.start(self.owner)
        self.owner.friends.request("settings", contacts=["a"])
        self.guest = self.core("guest", "維修")

    def core(self, name, agent):
        core = Core(self.root / name)
        core.register("a", "claude", agent)
        return core

    def invite(self, **changes):
        """An invitation from the owner. Changes are signed again with the inviter's own key."""
        f = self.owner.friends.request("invite")["friends"][-1]
        text = f["invitation"]
        if changes:
            msg = wire.verify(wire.decode(text.split("#invite=")[1]))
            keys = self.owner.friends.state["friends"][f["id"]]["keys"]
            text = "agentrooms://friends/#invite=" + wire.encode(wire.signed(keys, dict(msg, **changes)))
        return text

    def ask(self, op, core=None, **data):
        return service.request(core or self.guest, "POST", dict(data, op=op))

    def connect(self, invitation, core=None, **changes):
        return self.ask("connect", core, **dict(dict(invitation=invitation, name="小林", contact="a"), **changes))

    def untouched(self, core=None):
        core = core or self.guest
        self.assertIsNone(core.friends)
        self.assertFalse((core.data / "friends.json").exists())
        for name in ("config.json", "trusted-origin"):
            self.assertFalse((core.data / "friends" / name).exists(), name)

    def test_paste_connect_pair_and_exchange_a_letter_without_restart(self):
        fresh = service.request(self.guest, "GET", {})
        self.assertEqual((fresh["setup"], fresh["agents"]), (True, {"a": "維修"}))
        invitation = self.invite()
        with patch.object(relay.Client, "call") as call:
            self.assertEqual(self.ask("preview", invitation=invitation),
                             dict(name="小安", agent="管家", relay=self.origin))
        call.assert_not_called()      # looking at an invitation contacts nobody
        self.untouched()
        seen = self.connect(invitation)
        self.assertEqual((seen["origin"], seen["name"], seen["contacts"], seen["owner"]), (self.origin, "小林", ["a"], False))
        folder = self.guest.data / "friends"
        self.assertEqual(turn.read(folder / "config.json"),
                         dict(name="小林", origin=self.origin, wake_enabled=True, guarded_sessions={}))
        self.assertEqual((folder / "trusted-origin").read_text(), self.origin)
        self.ask("accept", invitation=invitation)
        a, b = self.owner.friends, self.guest.friends
        friends.pump(b, a)
        fid = b.request()["friends"][-1]["id"]
        for box in (a, b):
            box.request("confirm", fid=fid, code=friends.view(box, fid)["code"])
        friends.pump(a, b)
        friends.send(a, fid, "週六三點")
        friends.pump(a, b)
        self.assertEqual(friends.view(b, fid)["letters"][0]["text"], "週六三點")
        friends.send(b, fid, "好")
        friends.pump(b, a)
        self.assertEqual(friends.view(a, fid)["letters"][-1]["text"], "好")
        # A guest is a full user of this relay: it can invite someone else.
        self.assertIn("#invite=", b.request("invite")["friends"][-1]["invitation"])
        # The next start of the core reads what was written here.
        again = Core(self.guest.data)
        service.start(again)
        self.assertEqual(friends.view(again.friends, fid)["status"], "已開通")

    def test_connected_core_refuses_an_invitation_to_another_relay(self):
        self.connect(self.invite())
        other = self.invite(relay="https://other.invalid")
        for op in ("preview", "accept"):
            with self.assertRaisesRegex(RoomError, OTHER_RELAY):
                self.ask(op, invitation=other)
        self.assertEqual(self.connect(other)["origin"], self.origin)      # a late confirmation from another device
        self.assertEqual((self.guest.data / "friends/trusted-origin").read_text(), self.origin)

    def test_pin_outlives_a_lost_configuration(self):
        self.connect(self.invite())
        account = self.guest.friends.state["account"]
        (self.guest.data / "friends/config.json").unlink()
        again = Core(self.guest.data)
        for op in ("preview", "connect"):
            with self.assertRaisesRegex(RoomError, OTHER_RELAY):
                self.ask(op, again, invitation=self.invite(relay="https://other.invalid"), name="小林", contact="a")
        self.assertIsNone(again.friends)
        self.connect(self.invite(), again)
        self.assertEqual(again.friends.state["account"], account)

    def test_only_a_plain_https_address_is_accepted(self):
        for bad in ("http://relay.invalid", "https://relay.invalid/v1", "https://me@relay.invalid", "https://relay.invalid?x",
                    "https://relay.invalid:99999", "https://re\nlay.invalid", "https://rеlay.invalid", "ftp://relay.invalid", "", 7):
            invitation = self.invite(relay=bad)
            with self.subTest(bad=bad), patch.object(relay.Client, "call") as call:
                for op in ("preview", "connect"):
                    with self.assertRaises(RoomError) as caught:
                        self.ask(op, invitation=invitation, name="小林", contact="a")
                    if isinstance(bad, str):
                        self.assertEqual(str(caught.exception), service.NOT_HTTPS)
                call.assert_not_called()
        self.untouched()

    def test_tampered_or_expired_invitation(self):
        text = self.invite()
        with patch.object(service.time, "time", return_value=service.time.time() + relay.DAY), \
                self.assertRaisesRegex(RoomError, USED):
            self.ask("preview", invitation=text)
        msg, signature = json.loads(wire.decode(text.split("#invite=")[1]))
        forged = wire.encode(wire.pack([dict(msg, relay="https://other.invalid"), signature]))
        for bad in ("", "hello", text[:-9], "#invite=" + forged):
            with self.subTest(bad=bad[:9]), self.assertRaises(RoomError):
                self.ask("preview", invitation=bad)
        self.untouched()

    def test_refused_or_unreachable_relay_leaves_the_core_free_to_try_another(self):
        with self.assertRaisesRegex(RoomError, "中繼離線"):
            self.connect(self.invite(relay="https://127.0.0.1:1"))
        self.untouched()
        withdrawn = self.invite()
        fid = self.owner.friends.request()["friends"][-1]["id"]
        self.owner.friends.request("remove", fid=fid)
        self.owner.friends.sync()
        with self.assertRaisesRegex(RoomError, USED):
            self.connect(withdrawn)
        self.untouched()
        self.assertEqual(self.connect(self.invite())["origin"], self.origin)

    def test_lost_answers_do_not_burn_the_invitation(self):
        invitation, real = self.invite(), relay.Client.call

        def lost(client, op, key, **args):
            real(client, op, key, **args)
            raise TimeoutError()

        with patch.object(relay.Client, "call", lost), self.assertRaisesRegex(RoomError, "中繼離線"):
            self.connect(invitation)
        self.untouched()
        self.connect(invitation)
        self.ask("accept", invitation=invitation)
        self.assertEqual(self.guest.friends.request()["friends"][-1]["status"], "待核對")

    def test_failed_start_is_rolled_back(self):
        invitation = self.invite()
        with patch.object(turn, "contacts", side_effect=PermissionError()), self.assertRaises(RoomError):
            self.connect(invitation)
        self.untouched()
        self.connect(invitation)

    def test_name_and_contact_are_checked_first(self):
        invitation = self.invite()
        with patch.object(relay.Client, "call") as call:
            for changes in (dict(name=" "), dict(name="x" * 61), dict(contact="nobody"), dict(contact=["a"])):
                with self.subTest(changes=changes), self.assertRaises(RoomError):
                    self.connect(invitation, **changes)
        call.assert_not_called()
        self.untouched()

    def test_own_relay_key_is_never_sent_to_the_inviter(self):
        folder = self.guest.data / "friends"
        folder.mkdir()
        (folder / "owner.key").write_text(relay.token())
        invitation = self.invite()
        with patch.object(relay.Client, "call") as call, self.assertRaisesRegex(RoomError, "owner.key"):
            self.connect(invitation)
        call.assert_not_called()
        self.untouched()

    def test_broken_configuration_is_reported_and_kept(self):
        folder = self.guest.data / "friends"
        folder.mkdir()
        (folder / "config.json").write_text("{")
        for method, data in (("GET", {}), ("POST", dict(op="connect", invitation=self.invite(), name="小林", contact="a"))):
            with self.assertRaisesRegex(RoomError, "config.json"):
                service.request(self.guest, method, data)
        self.assertEqual((folder / "config.json").read_text(), "{")

    def test_both_entries_need_the_owner_and_explain_missing_libraries(self):
        for remote in (False, True):
            port = self.enterContext(lab.serving(server.ThreadingHTTPServer(
                (relay.HOST, 0), server.make_handler(self.guest, remote=remote))))

            def get(key=""):
                conn = http.client.HTTPConnection(relay.HOST, port, timeout=3)
                self.addCleanup(conn.close)
                conn.request("GET", "/api/friends", headers={"Authorization": "Bearer " + key})
                res = conn.getresponse()
                return res.status, json.loads(res.read())

            self.assertEqual(get()[0], 401)
            self.assertEqual(get(self.guest.issue_key(USER, "a")["key"])[0], 403)
            key = self.guest.issue_key(USER, USER)["key"]
            status, body = get(key)
            self.assertEqual((status, body["result"]["setup"]), (200, True))
            with patch.dict(sys.modules, {"rooms.friends.service": None}):
                status, body = get(key)
            self.assertEqual(status, 424)
            self.assertIn("libsodium", body["error"])

    def test_homebrew_library_is_found_outside_the_default_path(self):
        real = ctypes.util.find_library("sodium")
        brew = self.root / "libsodium.dylib"
        brew.touch()
        with patch.object(wire, "find_library", return_value=None), patch.object(wire, "BREW", ("/nowhere", str(brew))), \
                patch.object(wire.C, "CDLL", side_effect=lambda path: self.assertEqual(path, str(brew)) or lib):
            lib = wire._lib
            self.assertIs(wire._sodium(), lib)
        with patch.object(wire, "find_library", return_value=None), patch.object(wire, "BREW", ()), self.assertRaises(ImportError):
            wire._sodium()
        self.assertTrue(real)


if __name__ == "__main__":
    unittest.main()
