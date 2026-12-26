"""One-shot JSON-RPC bridge to an existing Codex CLI daemon (stdlib only)."""
import argparse
import base64
import hashlib
import json
import math
import os
import re
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

MAX_MESSAGE = 32 * 1024 * 1024
UNKNOWN = '結果不確定，先查紀錄。Do not retry automatically.'


class BridgeError(Exception):
    pass


class RPCError(BridgeError):
    pass


class WS:
    def __init__(self, path, timeout=30):
        self.timeout = timeout
        self.buf = b''
        self.serial = 0
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.deadline = time.monotonic() + timeout
            self._remaining()
            self.sock.connect(path)
            key = base64.b64encode(os.urandom(16)).decode('ascii')
            self.sock.sendall((
                'GET /rpc HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                f'Sec-WebSocket-Key: {key}\r\n\r\n'
            ).encode('ascii'))
            while b'\r\n\r\n' not in self.buf:
                if len(self.buf) > 16384:
                    raise BridgeError('WebSocket handshake too large')
                self._read()
            head, self.buf = self.buf.split(b'\r\n\r\n', 1)
            lines = head.decode('ascii').split('\r\n')
            headers = {name.lower(): value.strip() for name, value in
                       (line.split(':', 1) for line in lines[1:])}
            accept = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')
            ).digest()).decode('ascii')
            if (lines[0].split()[1] != '101'
                    or headers.get('sec-websocket-accept') != accept
                    or headers.get('upgrade', '').lower() != 'websocket'
                    or 'upgrade' not in [v.strip().lower() for v in
                                         headers.get('connection', '').split(',')]):
                raise BridgeError('Invalid WebSocket upgrade response')
        except Exception:
            self.close()
            raise

    def close(self):
        self.sock.close()

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Daemon request timed out')
        self.sock.settimeout(remaining)

    def _read(self):
        self._remaining()
        part = self.sock.recv(65536)
        if not part:
            raise EOFError('Daemon disconnected')
        self.buf += part

    def _take(self, size):
        while len(self.buf) < size:
            self._read()
        data, self.buf = self.buf[:size], self.buf[size:]
        return data

    def _frame(self, data, opcode=1):
        if len(data) > MAX_MESSAGE:
            raise BridgeError('Request too large')
        mask = os.urandom(4)
        size = len(data)
        length = (bytes([0x80 | size]) if size < 126 else
                  b'\xfe' + struct.pack('>H', size) if size < 65536 else
                  b'\xff' + struct.pack('>Q', size))
        frame = bytes([0x80 | opcode]) + length + mask
        frame += bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._remaining()
        self.sock.sendall(frame)

    def send(self, obj):
        self._frame(json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def recv(self):
        message = bytearray()
        fragmented = False
        while True:
            self._remaining()
            b0, b1 = self._take(2)
            opcode, final, size = b0 & 15, bool(b0 & 128), b1 & 127
            if b0 & 112 or b1 & 128:
                raise BridgeError('Invalid server WebSocket frame')
            if size == 126:
                size = struct.unpack('>H', self._take(2))[0]
            elif size == 127:
                size = struct.unpack('>Q', self._take(8))[0]
            if size > MAX_MESSAGE or len(message) + size > MAX_MESSAGE:
                raise BridgeError('Daemon message too large')
            if opcode >= 8 and (not final or size > 125):
                raise BridgeError('Invalid WebSocket control frame')
            payload = self._take(size)
            if opcode == 8:
                raise EOFError('Daemon closed WebSocket')
            if opcode == 9:
                self._frame(payload, opcode=10)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1) or (opcode == 0) != fragmented:
                raise BridgeError('Unexpected WebSocket data frame')
            message.extend(payload)
            if final:
                result = json.loads(message)
                if not isinstance(result, dict):
                    raise BridgeError('Daemon returned a non-object message')
                return result
            fragmented = True

    def call(self, method, params, mutation=False):
        self.serial += 1
        request_id = self.serial
        self.deadline = time.monotonic() + self.timeout
        try:
            self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
            while True:
                msg = self.recv()
                # Notifications and server requests are for the attached TUI.
                if msg.get('id') != request_id or 'method' in msg:
                    continue
                if 'error' in msg:
                    raise RPCError(msg['error'].get('message', str(msg['error'])))
                if 'result' not in msg:
                    raise BridgeError('Daemon response has no result')
                return msg['result']
        except RPCError:
            raise
        except Exception as error:
            if mutation:
                raise BridgeError(f'{error or type(error).__name__}; {UNKNOWN}') from error
            raise


def state(ws, thread_id):
    thread = ws.call('thread/read', {'threadId': thread_id, 'includeTurns': False})['thread']
    status = thread['status']
    kind = status['type']
    if kind not in ('idle', 'active', 'notLoaded', 'systemError'):
        raise BridgeError('Unknown thread status; no message sent')
    turn_id = None
    if kind == 'active':
        turns = ws.call('thread/turns/list', {
            'threadId': thread_id, 'limit': 1, 'sortDirection': 'desc', 'itemsView': 'notLoaded'
        })['data']
        if not turns or turns[0]['status'] != 'inProgress' or not turns[0].get('id'):
            raise BridgeError('Active turn could not be confirmed; no message sent. Query state again.')
        turn_id = turns[0]['id']
    return {'threadId': thread_id, 'threadRuntimeStatus': status,
            'isRunning': kind == 'active', 'activeTurnId': turn_id, 'cwd': thread.get('cwd')}


def git_roots(cwd):
    """cwd 是 git worktree（或 .git 放在別處）時，git 資料在 cwd 外面；回那些資料夾，讓沙盒也能寫，才能 commit。

    一般的 repo（.git 就在 cwd 裡）回空的，沙盒照原本的範圍。
    """
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        return []
    try:
        out = subprocess.run(['git', '-C', cwd, 'rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir'],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode:
        return []
    inside = os.path.realpath(cwd) + os.sep
    roots = []
    for line in out.stdout.splitlines():
        path = os.path.realpath(line.strip())
        if line.strip() and not (path + os.sep).startswith(inside) and path not in roots:
            roots.append(path)
    return roots


def guard(method, current, expected=None):
    kind = current['threadRuntimeStatus']['type']
    if method == 'turn/start' and kind == 'active':
        raise BridgeError('Thread is active; use turn/steer. No message sent.')
    if method == 'turn/steer' and kind != 'active':
        raise BridgeError('Thread is not active; use turn/start. No message sent.')
    if kind == 'systemError':
        raise BridgeError('Thread has a system error; no message sent.')
    if expected is not None and expected != current['activeTurnId']:
        raise BridgeError('expectedTurnId does not match the active turn; no message sent.')


def connect():
    codex_home = Path(os.environ.get('CODEX_HOME', '~/.codex')).expanduser()
    path = os.environ.get('CODEX_CLI_SOCKET', str(codex_home / 'app-server-control/app-server-control.sock'))
    timeout = float(os.environ.get('CODEX_CLI_TIMEOUT', '30'))
    if not math.isfinite(timeout) or timeout <= 0:
        raise BridgeError('CODEX_CLI_TIMEOUT must be a finite positive number')
    ws = WS(os.path.expanduser(path), timeout)
    try:
        ws.call('initialize', {'clientInfo': {'name': 'agent-rooms-cli-bridge', 'version': '1.0'}})
        ws.send({'jsonrpc': '2.0', 'method': 'initialized'})
    except Exception:
        ws.close()
        raise
    return ws


def start_thread(params):
    """Open a new daemon-owned thread with no window attached.

    cwd is required; model is optional (otherwise it comes from the account's config,
    and only this thread is affected either way).
    The sandbox is danger-full-access: a member the rooms open works like a Claude member,
    which can write anywhere the user can (the daemon would otherwise fall back to read-only,
    and workspace-write only opens the working folder and /tmp).
    Approvals are set to never: with no window, nobody could answer a prompt, so a
    command that needs one fails instead of waiting forever.
    """
    if set(params) - {'cwd', 'model'}:
        raise BridgeError('Unsupported parameters: ' + ', '.join(sorted(set(params) - {'cwd', 'model'})))
    if 'model' in params and (not isinstance(params['model'], str) or not params['model'].strip()):
        raise BridgeError('model must be a non-empty string')
    cwd = params.get('cwd')
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise BridgeError('cwd must be an existing absolute directory')
    ws = connect()
    try:
        opening = {'cwd': cwd, 'approvalPolicy': 'never', 'sandbox': 'danger-full-access'}
        if params.get('model'):
            opening['model'] = params['model']
        got = ws.call('thread/start', opening, mutation=True)
    finally:
        ws.close()
    return {'threadId': got['thread']['id'], 'cwd': got.get('cwd'), 'model': got.get('model'),
            'sandbox': got.get('sandbox'), 'approvalPolicy': got.get('approvalPolicy')}


def friend_ended(params):
    """Recover a lost terminal event without exporting any conversation history."""
    if (set(params) != {"threadId", "turnId", "promptHash"} or not isinstance(params["turnId"], str)
            or not re.fullmatch("[0-9a-f]{64}", params["promptHash"])):
        raise BridgeError("Invalid turn lookup")
    ws = connect()
    try:
        thread = params["threadId"]
        if state(ws, thread)["threadRuntimeStatus"]["type"] != "idle":
            return {"ended": False}
        recent = ws.call("thread/turns/list", {"threadId": thread, "limit": 8, "sortDirection": "desc"})
        for turn in recent["data"]:
            if not turn.get("id") or turn.get("status") not in ("completed", "interrupted", "failed"):
                continue
            if params["turnId"]:
                if turn["id"] == params["turnId"]:
                    return {"ended": True}
                continue
            # A lost start response has no turn ID. Require the entire unique
            # input as the first user message. Never infer identity from time.
            user = next((i for i in turn.get("items", []) if i.get("type") == "userMessage"), {})
            content = user.get("content", [])
            if len(content) == 1 and content[0].get("type") == "text":
                if hashlib.sha256(content[0]["text"].encode()).hexdigest() == params["promptHash"]:
                    return {"ended": True}
        return {"ended": False}
    finally:
        ws.close()


def execute(request):
    if not isinstance(request, dict):
        raise BridgeError('Request must be a JSON object')
    method = request.get('method')
    if method not in ('friend/ended', 'thread/state', 'turn/start', 'turn/steer', 'thread/start', 'model/list'):
        raise BridgeError('Unsupported bridge method')
    params = request.get('params', {})
    if not isinstance(params, dict):
        raise BridgeError('params must be an object')
    if method == 'thread/start':
        return start_thread(params)
    if method == 'model/list':
        ws = connect()
        try:
            return ws.call('model/list', {})
        finally:
            ws.close()
    thread_id = params.get('threadId')
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise BridgeError('threadId required')
    if method == 'friend/ended':
        return friend_ended(params)
    allowed = {'threadId'}
    if method != 'thread/state':
        allowed |= {'input', 'clientUserMessageId'}
    if method == 'turn/start':
        allowed |= {'sandbox', 'sandboxPolicy', 'model', 'effort', 'friendPeer'}       # 房間開的成員：每一輪照開成員時指定的模型與推理強度
    for key in ('model', 'effort'):
        if key in params and (not isinstance(params[key], str) or not params[key].strip()):
            raise BridgeError(f'{key} must be a non-empty string')
    if params.get('sandbox', 'workspace-write') not in ('danger-full-access', 'workspace-write', 'read-only'):
        raise BridgeError('sandbox can only be danger-full-access, workspace-write or read-only')
    # 使用者自己開的對話在背景跑一輪：沙盒整份照它上一輪的
    policy = params.get('sandboxPolicy', {'type': 'readOnly'})
    if not isinstance(policy, dict) or policy.get('type') not in ('dangerFullAccess', 'workspaceWrite', 'readOnly'):
        raise BridgeError('sandboxPolicy type can only be dangerFullAccess, workspaceWrite or readOnly')
    if method == 'turn/steer':
        allowed.add('expectedTurnId')
    if set(params) - allowed:
        raise BridgeError('Unsupported parameters: ' + ', '.join(sorted(set(params) - allowed)))
    for key in ('expectedTurnId', 'clientUserMessageId'):
        if key in params and (not isinstance(params[key], str) or not params[key].strip()):
            raise BridgeError(f'{key} must be a non-empty string')
    inputs = params.get('input')
    if method != 'thread/state':
        if (not isinstance(inputs, list) or not inputs or any(
                not isinstance(i, dict) or i.get('type') != 'text'
                or not isinstance(i.get('text'), str) or not i['text'].strip() for i in inputs)):
            raise BridgeError('This adapter currently accepts non-empty text input only')
        inputs = [{'type': 'text', 'text': i['text'], 'text_elements': []} for i in inputs]
    ws = connect()
    try:
        if 'friendPeer' in params:
            # Check this exact connection before sending any external text. The
            # daemon can restart between the idle probe and turn/start.
            pid, _, _ = struct.unpack("3i", ws.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            if params["friendPeer"] != [pid, start]:
                raise BridgeError("Thread is not ready; no message sent.")
        current = state(ws, thread_id)
        if method == 'thread/state':
            return current
        guard(method, current, params.get('expectedTurnId'))
        # Rejoin the daemon-owned thread; do not override any of its settings.
        try:
            ws.call('thread/resume', {'threadId': thread_id, 'excludeTurns': True})
        except RPCError as error:
            # A thread opened by thread/start has no rollout until its first turn;
            # it is already loaded in the daemon, so it can take a turn as is.
            if 'no rollout found' not in str(error) or current['threadRuntimeStatus']['type'] != 'idle':
                raise
        current = state(ws, thread_id)
        guard(method, current, params.get('expectedTurnId'))
        if current['threadRuntimeStatus']['type'] not in ('idle', 'active'):
            raise BridgeError('Thread is not ready; no message sent.')
        outgoing = {'threadId': thread_id, 'input': inputs}
        if 'clientUserMessageId' in params:
            outgoing['clientUserMessageId'] = params['clientUserMessageId']
        for key in ('model', 'effort', 'sandboxPolicy'):
            if key in params:
                outgoing[key] = params[key]
        if params.get('sandbox') == 'danger-full-access':
            # 房間開的成員：跟 Claude 成員一樣能寫使用者能寫的地方（不只工作資料夾和 /tmp）
            outgoing['sandboxPolicy'] = {'type': 'dangerFullAccess'}
        elif params.get('sandbox') == 'read-only':
            # 職位不准改檔（例如常駐）：這一輪和之後的都唯讀；房間的事走 MCP 工具，不受沙盒影響
            outgoing['sandboxPolicy'] = {'type': 'readOnly'}
        elif 'sandbox' in params:
            # Threads opened before thread/start set a sandbox were read-only; this turn
            # and the ones after it get workspace-write, with network like a trusted window.
            outgoing['sandboxPolicy'] = {'type': 'workspaceWrite', 'networkAccess': True}
            extra = git_roots(current.get('cwd'))
            if extra:
                outgoing['sandboxPolicy']['writableRoots'] = extra
        if method == 'turn/steer':
            outgoing['expectedTurnId'] = current['activeTurnId']
            try:
                return ws.call(method, outgoing, mutation=True)
            except RPCError as error:
                # The server checks expectedTurnId before taking the input, so nothing was sent.
                # thread/turns/list can report an older turn as still in progress; the server names
                # the turn that is really active, so steer that one once.
                found = re.search(r'but found `([^`]+)`', str(error))
                if found and found.group(1) != outgoing['expectedTurnId']:
                    outgoing['expectedTurnId'] = found.group(1)
                    try:
                        return ws.call(method, outgoing, mutation=True)
                    except RPCError as again:
                        error = again
                if 'expected active turn id' in str(error) or 'no active turn' in str(error).lower():
                    raise BridgeError(f'The active turn changed before steering ({error}); No message sent.')
                raise
        return ws.call(method, outgoing, mutation=True)
    finally:
        ws.close()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise BridgeError(message)


def main(argv=None):
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('method', choices=['thread/state', 'turn/start', 'turn/steer', 'rpc'])
        parser.add_argument('thread_id', nargs='?')
        parser.add_argument('--text', help='For turn methods, omit to read text from stdin.')
        args = parser.parse_args(argv)
        if args.method == 'rpc':
            request = json.load(sys.stdin)
        else:
            if not args.thread_id:
                raise BridgeError('thread_id is required')
            request = {'method': args.method, 'params': {'threadId': args.thread_id}}
            if args.method.startswith('turn/'):
                text = args.text if args.text is not None else sys.stdin.read()
                request['params']['input'] = [{'type': 'text', 'text': text}]
        result = execute(request)
        print(json.dumps({'id': request.get('id'), 'result': result}, ensure_ascii=False))
        return 0
    except Exception as error:
        print(json.dumps({'error': {'message': str(error) or type(error).__name__}}, ensure_ascii=False))
        return 1
