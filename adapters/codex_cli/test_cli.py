"""Offline tests: no real daemon or conversation is contacted."""
import base64
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cli_bridge as bridge

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests'))
from clean_env import clean  # noqa: E402


def setUpModule():
    isolated = patch.dict(os.environ, clean(dict(os.environ)), clear=True)
    isolated.start()
    unittest.addModuleCleanup(isolated.stop)


class FakeDaemon:
    def __init__(self, statuses=('idle',), turn_status='inProgress', cwd=None):
        self.cwd = cwd
        self.statuses = iter(statuses)
        self.kind = 'idle'
        self.turn_status = turn_status
        self.calls = []
        self.closed = False

    def call(self, method, params, mutation=False):
        self.calls.append((method, params, mutation))
        if method == 'thread/read':
            self.kind = next(self.statuses, self.kind)
            return {'thread': {'status': {'type': self.kind}, 'cwd': self.cwd}}
        if method == 'thread/turns/list':
            return {'data': [{'id': 'turn-1', 'status': self.turn_status}]}
        if method == 'turn/start':
            return {'turn': {'id': 'turn-new', 'status': 'inProgress'}}
        if method == 'turn/steer':
            return {'turnId': params['expectedTurnId']}
        return {}

    def send(self, obj):
        self.calls.append((obj['method'], {}, False))

    def close(self):
        self.closed = True


def request(method, **extra):
    params = {'threadId': 'test-thread'}
    if method != 'thread/state':
        params['input'] = [{'type': 'text', 'text': '暗號'}]
    return {'id': 'request-7', 'method': method, 'params': {**params, **extra}}


def frame(payload, opcode=1, final=True):
    size = len(payload)
    header = bytes([opcode | (128 if final else 0)])
    length = bytes([size]) if size < 126 else b'\x7e' + struct.pack('>H', size) if size < 65536 else b'\x7f' + struct.pack('>Q', size)
    return header + length + payload


class FakeSocket:
    def __init__(self, response=b'', fail=None):
        self.response = response
        self.fail = fail
        self.writes = []
        self.closed = False

    def settimeout(self, value):
        pass

    def connect(self, path):
        pass

    def sendall(self, data):
        self.writes.append(data)
        if data.startswith(b'GET /rpc'):
            key = data.split(b'Sec-WebSocket-Key: ')[1].split(b'\r\n')[0]
            accept = base64.b64encode(hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
            self.response = (b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n' + self.response)

    def recv(self, size):
        if not self.response and self.fail:
            raise self.fail
        data, self.response = self.response[:size], self.response[size:]
        return data

    def close(self):
        self.closed = True


class AdapterTests(unittest.TestCase):
    def test_lost_friend_turn_only_recovers_with_matching_terminal_evidence(self):
        params = {"threadId": "fake", "turnId": "", "promptHash": hashlib.sha256(b"unique").hexdigest()}
        turn = {"id": "one", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "unique"}]}]}
        daemon = FakeDaemon()
        call = daemon.call
        daemon.call = lambda method, p: {"data": [turn]} if method == "thread/turns/list" else call(method, p)
        with patch.object(bridge, "connect", return_value=daemon):
            def ended(**overrides):
                return bridge.execute(dict(method="friend/ended", params=dict(params, **overrides)))
            self.assertEqual(ended(), {"ended": True})
            self.assertFalse(ended(promptHash="0"*64)["ended"])
            self.assertFalse(ended(turnId="another")["ended"])
            self.assertTrue(ended(turnId="one")["ended"])
            turn["status"] = "inProgress"
            self.assertFalse(ended()["ended"])
            self.assertFalse(ended(turnId="one")["ended"])

    def execute(self, daemon, req):
        with patch.object(bridge, 'WS', return_value=daemon):
            return bridge.execute(req)

    def test_state_active_id_without_resume(self):
        daemon = FakeDaemon(('active',))
        state = self.execute(daemon, request('thread/state'))
        self.assertTrue(state['isRunning'])
        self.assertEqual(state['activeTurnId'], 'turn-1')
        self.assertNotIn('thread/resume', [c[0] for c in daemon.calls])
        self.assertTrue(daemon.closed)

    @unittest.skipUnless(sys.platform == "linux", "Linux peer credentials")
    def test_friend_start_rechecks_the_connected_daemon(self):
        daemon = FakeDaemon()
        daemon.sock, other = socket.socketpair()
        self.addCleanup(daemon.sock.close)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(bridge.BridgeError, "not ready"):
            self.execute(daemon, request("turn/start", friendPeer=[os.getpid(), "old"]))
        self.assertEqual([c[0] for c in daemon.calls], ["initialize", "initialized"])
        start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
        self.execute(daemon, request("turn/start", friendPeer=[os.getpid(), start]))
        self.assertNotIn("friendPeer", daemon.calls[-1][1])

    def test_start_inherits_settings(self):
        daemon = FakeDaemon()
        self.execute(daemon, request('turn/start'))
        self.assertIn(('thread/resume', {'threadId': 'test-thread', 'excludeTurns': True}, False), daemon.calls)
        self.assertEqual(daemon.calls[-1], ('turn/start', {
            'threadId': 'test-thread', 'input': [{'type': 'text', 'text': '暗號', 'text_elements': []}]}, True))

    def test_steer_supplies_current_turn_id(self):
        daemon = FakeDaemon(('active',))
        result = self.execute(daemon, request('turn/steer', clientUserMessageId='marker'))
        self.assertEqual(result, {'turnId': 'turn-1'})
        self.assertEqual(daemon.calls[-1][1]['expectedTurnId'], 'turn-1')
        self.assertEqual(daemon.calls[-1][1]['clientUserMessageId'], 'marker')

    def test_steer_rejected_because_the_turn_changed_is_not_sent(self):
        daemon = FakeDaemon(('active',))
        real = daemon.call
        def call(method, params, mutation=False):
            if method == 'turn/steer':
                daemon.calls.append((method, params, mutation))
                raise bridge.RPCError('expected active turn id `turn-1` but found `turn-2`')
            return real(method, params, mutation)
        daemon.call = call
        with self.assertRaisesRegex(bridge.BridgeError, 'No message sent'):   # 轉送程式看到這句會重試，不會當成送過
            self.execute(daemon, request('turn/steer'))

    def test_steer_retries_once_with_the_turn_the_server_names(self):
        daemon = FakeDaemon(('active',))
        real = daemon.call
        tried = []
        def call(method, params, mutation=False):
            if method == 'turn/steer':
                tried.append(params['expectedTurnId'])
                if params['expectedTurnId'] == 'turn-1':      # thread/turns/list 回了舊的那一輪
                    raise bridge.RPCError('expected active turn id `turn-1` but found `turn-2`')
                return {'turnId': params['expectedTurnId']}
            return real(method, params, mutation)
        daemon.call = call
        self.assertEqual(self.execute(daemon, request('turn/steer')), {'turnId': 'turn-2'})
        self.assertEqual(tried, ['turn-1', 'turn-2'])

    def test_guards_do_not_send(self):
        for method, status, error in [('turn/start', 'active', 'turn/steer'), ('turn/steer', 'idle', 'turn/start')]:
            with self.subTest(method=method):
                daemon = FakeDaemon((status,))
                with self.assertRaisesRegex(bridge.BridgeError, error):
                    self.execute(daemon, request(method))
                self.assertFalse(any(c[2] for c in daemon.calls))
                self.assertNotIn('thread/resume', [c[0] for c in daemon.calls])

    def test_changed_state_after_resume_blocks_start(self):
        daemon = FakeDaemon(('idle', 'active'))
        with self.assertRaisesRegex(bridge.BridgeError, 'use turn/steer'):
            self.execute(daemon, request('turn/start'))
        self.assertFalse(any(c[2] for c in daemon.calls))

    def test_stale_expected_id_and_inconsistent_snapshot_fail_closed(self):
        for daemon, req in [(FakeDaemon(('active',)), request('turn/steer', expectedTurnId='old')),
                            (FakeDaemon(('active',), 'completed'), request('turn/steer'))]:
            with self.assertRaises(bridge.BridgeError):
                self.execute(daemon, req)
            self.assertFalse(any(c[2] for c in daemon.calls))

    def test_member_model_and_effort_reach_the_turn(self):
        daemon = FakeDaemon(('idle', 'idle'))
        self.execute(daemon, request('turn/start', model='gpt-5.6-sol', effort='medium'))
        sent = [c[1] for c in daemon.calls if c[0] == 'turn/start']
        self.assertEqual((sent[0]['model'], sent[0]['effort']), ('gpt-5.6-sol', 'medium'))

    def test_worktree_member_can_write_its_git_data(self):
        # worktree 的 git 資料在主 repo 的 .git 裡（cwd 外面）：沙盒要能寫，成員才能 commit
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda *a, cwd: subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True)
            main, wt = os.path.join(tmp, 'main'), os.path.join(tmp, 'wt')
            os.mkdir(main)
            run('init', '-q', cwd=main)
            run('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'x', cwd=main)
            run('worktree', 'add', '-q', wt, '-b', 'side', cwd=main)
            real = os.path.realpath(os.path.join(main, '.git'))
            for cwd, roots in [(wt, [os.path.join(real, 'worktrees', 'wt'), real]), (main, None)]:
                with self.subTest(cwd=cwd):
                    daemon = FakeDaemon(('idle', 'idle'), cwd=cwd)
                    self.execute(daemon, request('turn/start', sandbox='workspace-write'))
                    policy = [c[1] for c in daemon.calls if c[0] == 'turn/start'][0]['sandboxPolicy']
                    self.assertEqual(policy.get('writableRoots'), roots)

    def test_room_members_get_full_access_like_claude_members(self):
        # 房間開的 Codex 成員跟 Claude 成員一樣能寫使用者能寫的地方，不只工作資料夾（2026-12-21）
        daemon = FakeDaemon(('idle', 'idle'))
        self.execute(daemon, request('turn/start', sandbox='danger-full-access'))
        policy = [c[1] for c in daemon.calls if c[0] == 'turn/start'][0]['sandboxPolicy']
        self.assertEqual(policy, {'type': 'dangerFullAccess'})

    def test_read_only_turn_for_limited_roles(self):
        # 職位不准改檔（常駐）：轉送程式帶 read-only，這一輪的沙盒就是唯讀
        daemon = FakeDaemon(('idle', 'idle'))
        self.execute(daemon, request('turn/start', sandbox='read-only'))
        policy = [c[1] for c in daemon.calls if c[0] == 'turn/start'][0]['sandboxPolicy']
        self.assertEqual(policy, {'type': 'readOnly'})
        with patch.object(bridge, 'WS') as ws:
            with self.assertRaises(bridge.BridgeError):
                bridge.execute(request('turn/start', sandbox='anything-else'))
            ws.assert_not_called()

    def test_background_turn_of_a_users_own_thread_keeps_its_policy(self):
        # 使用者自己開的對話在背景跑一輪（私訊）：沙盒整份照帶，核准設定不能改
        policy = {'type': 'workspaceWrite', 'writableRoots': ['/a'], 'networkAccess': False}
        daemon = FakeDaemon(('idle', 'idle'))
        self.execute(daemon, request('turn/start', sandboxPolicy=policy))
        sent = [c[1] for c in daemon.calls if c[0] == 'turn/start'][0]
        self.assertEqual(sent['sandboxPolicy'], policy)
        self.assertNotIn('approvalPolicy', sent)
        with patch.object(bridge, 'WS') as ws:
            for bad in ({'sandboxPolicy': {'type': 'other'}}, {'sandboxPolicy': 'readOnly'}, {'approvalPolicy': 'never'}):
                with self.assertRaises(bridge.BridgeError):
                    bridge.execute(request('turn/start', **bad))
            ws.assert_not_called()

    def test_invalid_input_never_connects(self):
        with patch.object(bridge, 'WS') as ws:
            for req in [None, {}, request('turn/start', input=[]), request('turn/start', model=3), request('turn/start', effort=''),
                        request('turn/steer', expectedTurnId=3)]:
                with self.assertRaises(bridge.BridgeError):
                    bridge.execute(req)
            ws.assert_not_called()

    def test_rpc_envelopes(self):
        with patch.object(bridge, 'WS', return_value=FakeDaemon()), patch('sys.stdin', io.StringIO(json.dumps(request('thread/state')))), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(bridge.main(['rpc']), 0)
            self.assertEqual(json.loads(out.getvalue())['id'], 'request-7')
        with patch('sys.stdin', io.StringIO('bad JSON')), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(bridge.main(['rpc']), 1)
            self.assertEqual(set(json.loads(out.getvalue())), {'error'})


class TransportTests(unittest.TestCase):
    def connect(self, sock):
        with patch.object(bridge.socket, 'socket', return_value=sock):
            return bridge.WS('/unused', timeout=1)

    def test_fragmented_message_with_ping_and_notifications(self):
        payload = json.dumps({'id': 1, 'result': {'text': '好'}}).encode()
        sock = FakeSocket(frame(b'{"method":"event"}') + frame(payload[:9], final=False) + frame(b'ping', opcode=9) + frame(payload[9:], opcode=0))
        ws = self.connect(sock)
        self.assertEqual(ws.call('test', {}), {'text': '好'})
        self.assertEqual(sock.writes[-1][0], 0x8a)  # masked pong
        self.assertTrue(sock.writes[-1][1] & 128)
        ws.close()

    def test_extended_lengths(self):
        for size in (200, 70000):
            data = {'id': 1, 'result': 'x' * size}
            sock = FakeSocket(frame(json.dumps(data).encode()))
            ws = self.connect(sock)
            self.assertEqual(ws.call('test', {'text': 'x' * size}), data['result'])
            self.assertTrue(sock.writes[-1][1] & 128)
            ws.close()

    def test_timeout_and_disconnect_after_send_never_retry(self):
        for fail in (None, TimeoutError('timeout')):
            sock = FakeSocket(fail=fail)
            ws = self.connect(sock)
            with self.assertRaisesRegex(bridge.BridgeError, '結果不確定，先查紀錄'):
                ws.call('turn/start', {}, mutation=True)
            self.assertEqual(len(sock.writes), 2)  # handshake plus exactly one mutation
            ws.close()

    def test_rpc_error_is_reported_verbatim(self):
        sock = FakeSocket(frame(b'{"id":1,"error":{"message":"turn mismatch"}}'))
        ws = self.connect(sock)
        with self.assertRaisesRegex(bridge.RPCError, '^turn mismatch$'):
            ws.call('turn/steer', {}, mutation=True)
        self.assertEqual(len(sock.writes), 2)
        ws.close()


if __name__ == '__main__':
    unittest.main()
