#!/usr/bin/env python3
"""Repeatable stdio integration test using only a new temporary core and fake sessions."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'tests'))
from clean_env import clean  # noqa: E402
from core_ports import wait_ports  # noqa: E402

EXPECTED = {
    'room_join', 'room_leave', 'room_who', 'room_read', 'room_say', 'room_quote', 'room_dm', 'room_dm_read', 'room_wake_at', 'room_wake_at_list', 'room_wake_at_cancel',
    'room_friends', 'room_friend_send', 'room_whiteboard_get', 'room_whiteboard_set', 'room_neighbor_boards', 'room_hosts', 'room_host', 'room_tools', 'room_tool_map', 'room_threads', 'room_thread_close',
    'room_moves', 'room_calendar', 'room_calendar_add', 'room_calendar_remove', 'room_dnd', 'task_new', 'task_list', 'task_claim', 'task_submit',
    'task_close', 'task_park', 'task_revise', 'task_drop', 'task_amend',
    'room_plan', 'room_plan_add', 'room_plan_set', 'room_plan_rm', 'room_plan_row_add', 'room_plan_row_set',
    'room_plan_row_approve', 'room_plan_row_rm', 'room_plan_notebook',
    'room_spawn', 'room_merge', 'room_adopt', 'room_quota', 'room_create', 'room_host_assign', 'room_move', 'room_off', 'room_on',
    'room_role', 'room_resume', 'room_hops',
}
# room_quota 讀這台機器真的帳號額度，不在暫存核心的範圍裡：清單裡要有，但這支測試不呼叫（tests/test_mcp_admin.py 另測）
NOT_CALLED = {'room_quota'}


class Client:
    def __init__(self, process):
        self.process = process
        self.serial = 0
        self.records = []
        self.called = set()

    def write(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + '\n').encode())
        self.process.stdin.flush()

    def read(self):
        ready, _, _ = select.select([self.process.stdout], [], [], 35)
        assert ready, 'MCP response timed out'
        line = self.process.stdout.readline()
        assert line, 'MCP exited without response'
        return json.loads(line)

    def rpc(self, method, params=None, error=None):
        self.serial += 1
        message = {'jsonrpc': '2.0', 'id': self.serial, 'method': method}
        if params is not None:
            message['params'] = params
        self.write(message)
        response = self.read()
        self.records.append({'request': message, 'response': response})
        assert response['id'] == self.serial, response
        assert response['jsonrpc'] == '2.0', response
        if error is not None:
            assert response['error']['code'] == error, response
            return response['error']
        assert 'error' not in response, response
        return response['result']

    def tool(self, tool, session='mcp-a', fail=False, legacy=False, **arguments):
        """照 Codex 的方式呼叫：身分放在 _meta.threadId（Codex 自己填），arguments 不帶 session。
        legacy=True 是沒有 _meta 的舊用戶端：身分只能寫在 arguments。"""
        self.called.add(tool)
        params = {'name': tool, 'arguments': {'session': session, **arguments} if legacy else arguments}
        if not legacy:
            params['_meta'] = {'threadId': session, 'x-codex-turn-metadata': {'thread_id': session}}
        result = self.rpc('tools/call', params)
        assert result['isError'] == fail, result
        assert len(result['content']) == 1 and result['content'][0]['type'] == 'text', result
        text = result['content'][0]['text']
        return text if fail else json.loads(text)


def direct_error(base_url, path, body):
    request = urllib.request.Request(base_url + path, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=5):
            raise AssertionError('Core unexpectedly allowed the forbidden action')
    except urllib.error.HTTPError as error:
        with error:
            return json.load(error)['error']


def stop(process, eof=False):
    if process is None:
        return
    if eof and process.poll() is None:
        process.stdin.close()
    elif process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()  # Only this recorded child PID.
        process.wait(timeout=5)


def main():
    base = Path(tempfile.mkdtemp(prefix='rooms-mcp-test-'))
    core = mcp = client = None
    report = {'tempDir': str(base), 'status': 'incomplete'}
    core_log = (base / 'core.log').open('wb')
    mcp_log = (base / 'mcp.stderr').open('wb')
    try:
        env = {**clean(dict(os.environ)), 'ROOMS_LANG': 'zh', 'ROOMS_HOST': '127.0.0.1', 'ROOMS_PORT': '0',
               'ROOMS_JUDGE': 'off', 'ROOMS_STATE_DIR': str(base / 'state'),
               'ROOMS_DATA': str(base / 'data'),
               'ROOMS_HISTORY_SEARCH': str(base / 'no-hs'),        # 不查這台電腦真的聊天紀錄
               'PYTHONDONTWRITEBYTECODE': '1'}
        core = subprocess.Popen([str(REPO / 'bin/rooms-serve')], cwd=base, env=env,
                                stdout=core_log, stderr=subprocess.STDOUT)
        port, remote = wait_ports(core, base / 'core.log')
        assert remote is None
        base_url = env['ROOMS_URL'] = f'http://127.0.0.1:{port}'
        report.update(corePid=core.pid, url=base_url)
        print(f'Core PID={core.pid}; ROOMS_DATA={env["ROOMS_DATA"]}; ROOMS_URL={base_url}', flush=True)
        with urllib.request.urlopen(base_url + '/api/overview', timeout=5) as response:
            assert json.load(response)['result'] == {'rooms': [], 'agents': [], 'globals': {}, 'role_titles': {'maintainer': '維修', 'resident': '常駐'}, 'role_perms': {'resident': {'edit': False, 'spawn': True, 'cross_room': True, 'commands': []}}, 'calendar': [], 'plan_open': 0, 'handoff': [], 'tools': [], 'tool_kinds': {'dashboard': '儀表板', 'database': '資料庫與檢視介面', 'assistant': '助手工具'}, 'user': {'id': 'user', 'name': 'user'}, 'labels': {'owner': '負責人'}, 'settings': {'context': {}, 'member_layout': 'spread', 'language': 'zh', 'languages': {'zh': '中文', 'en': 'English'}}, 'gate_enforce_ready': False}
        mcp = subprocess.Popen([sys.executable, '-B', str(REPO / 'adapters/mcp/server.py')],
                               cwd=base, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=mcp_log, bufsize=0)
        client = Client(mcp)
        report['mcpPid'] = mcp.pid
        # The requested initialization-based protocol is explicitly negotiated.
        init = client.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                       'clientInfo': {'name': 'rooms-test', 'version': '1'}})
        assert init['protocolVersion'] == '2025-11-25'
        assert init['capabilities'] == {'tools': {'listChanged': False}}
        client.write({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        listed = client.rpc('tools/list')['tools']
        assert len(listed) == len(EXPECTED) and {tool['name'] for tool in listed} == EXPECTED
        for tool in listed:
            assert 'session' not in tool['inputSchema']['required']      # 身分由 Codex 帶，不靠模型填
            assert 'as' not in tool['inputSchema']['properties']
            assert tool['inputSchema']['additionalProperties'] is False
        report['tools'] = sorted(EXPECTED)
        print(f'PASS initialize -> tools/list: {len(EXPECTED)} tools; identity from _meta; no listen', flush=True)

        def cli(*args):
            result = subprocess.run([str(REPO / 'bin/room'), *args], cwd=base, env=env,
                                    capture_output=True, text=True, timeout=10, check=True)
            assert not result.stderr, result.stderr
            return json.loads(result.stdout)

        assert cli('register', '--session', 'mcp-a')['session'] == 'mcp-a'
        room_id = cli('create', 'MCP 測試', '--session', 'mcp-a')['room_id']
        for session in ('mcp-a', 'mcp-b'):
            joined = client.tool('room_join', session, room_id=room_id)
            assert joined['session'] == session and joined['room_id'] == room_id
        post = client.tool('room_say', text='MCP stdio 測試\n第二行 @mcp-b')
        assert post['from'] == 'mcp-a' and post['room_id'] == room_id
        # 原話：成員說的不算使用者說的，標查無
        assert client.tool('room_say', text='轉述', quotes=['沒有人說過這一句'])['quotes'] == [{'text': '沒有人說過這一句', 'found': False}]
        assert client.tool('room_quote', text='MCP stdio 測試')['found'] is False
        task = client.tool('task_new', objective='完成 MCP 測試', criteria='mcp-b 提交，由 mcp-a 檢查')
        task_id = task['id']
        assert task['verifier'] == 'mcp-a'
        assert client.tool('task_claim', 'mcp-b', task_id=task_id)['status'] == 'active'
        assert client.tool('task_submit', 'mcp-b', task_id=task_id, note='已測試 stdio 流程')['status'] == 'review'
        assert client.tool('task_close', task_id=task_id, result='achieved', note='檢查通過')['status'] == 'achieved'
        print(f'PASS CLI register/create {room_id} -> MCP join(a,b)/say/new/claim/submit/close {task_id}', flush=True)

        who = client.tool('room_who')
        assert {member['session'] for member in who['members']} == {'mcp-a', 'mcp-b'}
        history = client.tool('room_read', since=post['seq'] - 1, limit=1)
        assert len(history) == 1 and history[0] == post
        assert client.tool('room_whiteboard_set', text='白板\nMCP') is None
        assert client.tool('room_whiteboard_get', 'mcp-b', room_id=room_id) == '白板\nMCP'
        assert client.tool('room_neighbor_boards') == []          # 沒有接上的房
        assert any(h['room_id'] == room_id for h in client.tool('room_hosts'))
        assert client.tool('room_host', 'mcp-b', fail=True, room_id=room_id, quote='沒有人說過這句話')   # 沒有使用者的原話：擋
        # 使用者登記一個本機工具、接到這間房：成員看得到它和它的程式圖
        def as_user(path, **body):
            req = urllib.request.Request(base_url + path, data=json.dumps(dict(body, **{'as': 'user'})).encode(),
                                         method='POST', headers={'Content-Type': 'application/json'})
            return json.load(urllib.request.urlopen(req))['result']
        repo = os.path.dirname(os.path.abspath(__file__))
        kit = as_user('/api/tools', name='測試工具', category='assistant', url='http://127.0.0.1:9', repo=repo)
        as_user('/api/tools/link', id=kit['id'], room_id=room_id)
        assert [t['name'] for t in client.tool('room_tools', 'mcp-b')] == ['測試工具']
        assert '程式圖' in client.tool('room_tool_map', 'mcp-b', tool_id=kit['id'])
        # mcp-b 領任務、交件就算回應了 @，提及的線頭已經自動關掉；再 @ 一次開一條新的來測關閉
        client.tool('room_say', text='再確認一次 @mcp-b')
        threads = client.tool('room_threads')
        mention = next(item for item in threads if item['kind'] == 'mention')
        assert client.tool('room_thread_close', 'mcp-b', thread_id=mention['id'], note='已處理')['closed']
        assert not client.tool('room_threads', **{'all': False})
        assert len(client.tool('room_threads', **{'all': True})) >= 2
        assert client.tool('room_moves', 'mcp-b')[-1]['to'] == room_id
        event = client.tool('room_calendar_add', 'mcp-b', date='2030-01-02', title='課', time='14:00')
        assert client.tool('room_calendar', 'mcp-b') == []        # 沒標房間：一般成員看不到
        mine = client.tool('room_calendar_add', 'mcp-b', date='2030-01-03', title='房裡的課', rooms=[room_id])
        assert [e['title'] for e in client.tool('room_calendar', 'mcp-b')] == ['房裡的課']
        client.tool('room_calendar_remove', 'mcp-b', id=mine['id'])
        client.tool('room_calendar_remove', 'mcp-b', id=event['id'])
        assert client.tool('room_calendar', 'mcp-b') == []
        assert client.tool('room_dnd', 'mcp-b', on=True)['dnd'] is True
        assert client.tool('room_say', 'mcp-b', text='勿擾中照指令發送')['from'] == 'mcp-b'
        assert client.tool('room_dnd', 'mcp-b', on=False)['dnd'] is False
        assert client.tool('task_list')[0]['id'] == task_id
        assert client.tool('task_amend', task_id=task_id, to='failed', reason='測試更正')['status'] == 'failed'
        extra = client.tool('task_new', objective='暫停流程', criteria='測試全部入口')['id']
        client.tool('task_claim', 'mcp-b', task_id=extra)
        assert client.tool('task_park', 'mcp-b', task_id=extra, reason='測試暫停')['status'] == 'parked'
        changed = client.tool('task_revise', task_id=extra, objective='改寫後目標', criteria='新條件', reason='測試改寫')
        assert changed['objective'] == '改寫後目標' and changed['criteria'] == '新條件'
        assert client.tool('task_drop', task_id=extra, reason='測試取消')['status'] == 'dropped'
        print('PASS who/read(since,limit)/whiteboard/threads(all)/close/moves/dnd/list/amend/park/revise/drop', flush=True)

        # 看板：成員只能讀自己房的卡；派到自己房的卡可以加列、改自己房或沒標房的列，不能刪；卡本身由使用者改
        card = as_user('/api/plan', title='MCP 專案', rooms=[room_id])
        other_room = as_user('/api/rooms', name='別房')['room_id']
        as_user(f"/api/plan/{card['id']}/rows", text='我們房的', room=room_id)
        as_user(f"/api/plan/{card['id']}/rows", text='別房的', room=other_room)
        hidden = as_user('/api/plan', title='別房專案', rooms=[other_room])
        seen = client.tool('room_plan', 'mcp-b')
        assert [c['id'] for c in seen['cards']] == [card['id']], seen
        done = client.tool('room_plan_row_set', 'mcp-b', card_id=card['id'], index=1, status='blocked', note='等審稿')
        assert done['rows'][0]['status'] == 'blocked' and done['rows'][0]['note'] == '等審稿'
        assert '只能改你房間的列' in client.tool('room_plan_row_set', 'mcp-b', fail=True, card_id=card['id'], index=2, status='done')
        assert client.tool('room_plan_add', 'mcp-b', fail=True, title='成員不能開卡')
        assert client.tool('room_plan_set', 'mcp-b', fail=True, card_id=card['id'], status='done')
        added = client.tool('room_plan_row_add', 'mcp-b', card_id=card['id'], text='成員加的')   # 派到的房可以加列
        assert added['rows'][-1]['text'] == '成員加的' and added['log'][-1]['action'] == 'add'
        assert client.tool('room_plan_row_rm', 'mcp-b', fail=True, card_id=card['id'], index=1)
        assert client.tool('room_plan_rm', 'mcp-b', fail=True, card_id=hidden['id'])
        assert '記事本只有使用者和全域角色看得到' == client.tool('room_plan_notebook', 'mcp-b', fail=True)
        assert client.tool('room_plan_add', fail=True, title='x', rooms='R1') == 'rooms 必須是 array'
        # 指定全域角色（只在本機做）之後，它能讀寫整張看板、讀記事本
        as_user('/api/global', session='mcp-a', kind='resident')
        as_user('/api/plan/notebook', text='記事本 MCP')
        assert client.tool('room_plan_notebook')['text'] == '記事本 MCP'
        assert client.tool('room_plan_row_approve', fail=True, card_id=card['id'], rows=[1])          # 代勾沒附原話
        assert '必須是整數陣列' in client.tool('room_plan_row_approve', fail=True, card_id=card['id'], rows=['1'], quote='這兩列都做')
        assert '查不到' in client.tool('room_plan_row_approve', fail=True, card_id=card['id'], rows=[1], quote='他沒有說過這一句話')
        as_user(f'/api/rooms/{room_id}/post', text='我們房的跟別房的都做吧')
        got = client.tool('room_plan_row_approve', card_id=card['id'], rows=[1, 2], quote='我們房的跟別房的都做吧')['rows']
        assert [r['approved']['quote'] for r in got[:2]] == ['我們房的跟別房的都做吧'] * 2 and 'approved' not in got[2]
        assert 'approved' not in client.tool('room_plan_row_approve', card_id=card['id'], rows=[2], off=True)['rows'][1]
        made = client.tool('room_plan_add', title='常駐開的卡', rooms=[room_id], status='doing')
        assert made['status'] == 'doing' and made['rooms'] == [room_id]
        assert client.tool('room_plan_set', card_id=made['id'], rooms=[])['rooms'] == []
        assert len(client.tool('room_plan_row_add', card_id=made['id'], text='一列', task=task_id)['rows']) == 1
        row = client.tool('room_plan_row_set', card_id=made['id'], index=1, text='改字', task='')['rows'][0]
        assert row['text'] == '改字' and 'task' not in row, row
        due = '2027-01-15T21:00'
        assert client.tool('room_plan_set', card_id=made['id'], deadline=due)['deadline'] == due
        assert 'deadline' not in client.tool('room_plan_set', card_id=made['id'], deadline='')
        assert client.tool('room_plan_row_set', card_id=made['id'], index=1, deadline=due)['rows'][0]['deadline'] == due
        assert 'deadline' not in client.tool('room_plan_row_set', card_id=made['id'], index=1, deadline='')['rows'][0]
        # 房內排名：沒連房的卡排在全域一組，新卡排最後；全域角色插隊後其他卡往後讓，成員不能排；舊的 priority 參數沒了
        assert client.tool('room_plan_set', card_id=made['id'], title='常駐開的卡')['rank'] == {'_': 1}
        second = client.tool('room_plan_add', title='也沒房')
        assert second['rank'] == {'_': 2}
        assert client.tool('room_plan_set', card_id=second['id'], rank=1)['rank'] == {'_': 1}
        assert client.tool('room_plan_set', card_id=made['id'], rank=1, rank_room='_')['rank'] == {'_': 1}
        assert '從 1 起' in client.tool('room_plan_set', fail=True, card_id=made['id'], rank=0)
        assert '只有使用者和全域角色' in client.tool('room_plan_set', 'mcp-b', fail=True, card_id=card['id'], rank=1)
        assert '未知參數' in client.tool('room_plan_set', fail=True, card_id=made['id'], priority='high')
        # 疊卡：after 接在另一張後面（在等它），不能成環，成員不能接，空字串拆開
        assert client.tool('room_plan_set', card_id=second['id'], after=made['id'])['after'] == made['id']
        assert '一圈' in client.tool('room_plan_set', fail=True, card_id=made['id'], after=second['id'])
        assert '只有使用者和全域角色' in client.tool('room_plan_set', 'mcp-b', fail=True, card_id=card['id'], after=made['id'])
        assert 'after' not in client.tool('room_plan_set', card_id=second['id'], after='')
        assert '房間由使用者或全域角色改' in client.tool('room_plan_row_set', 'mcp-b', fail=True, card_id=card['id'], index=1, room=room_id)
        client.tool('room_plan_row_add', card_id=made['id'], text='二')
        client.tool('room_plan_rm', card_id=client.tool('room_plan')['cards'][-1]['id'])
        client.tool('room_plan_row_rm', card_id=made['id'], index=2)
        assert client.tool('room_plan_row_rm', card_id=made['id'], index=1)['rows'] == []
        assert client.tool('room_plan_rm', card_id=made['id'])['id'] == made['id']
        assert len(client.tool('room_plan')['cards']) == 2
        as_user('/api/global', session='mcp-a', kind='')
        print('PASS plan tools: member sees own-room cards, reports own rows; global role edits the board', flush=True)

        own = client.tool('task_new', objective='自我檢查禁止測試', criteria='核心必須拒絕', verifier='mcp-b')['id']
        client.tool('task_claim', 'mcp-b', task_id=own)
        client.tool('task_submit', 'mcp-b', task_id=own, note='只用來驗證拒絕')
        original = direct_error(base_url, f'/api/tasks/{own}/close',
                                {'as': 'mcp-b', 'result': 'achieved', 'note': '自我檢查'})
        forwarded = client.tool('task_close', 'mcp-b', fail=True, task_id=own,
                                result='achieved', note='自我檢查')
        assert original == forwarded == '不能檢查自己交的任務'
        report['coreError'] = {'original': original, 'forwarded': forwarded, 'isError': True}
        print(f'PASS core error verbatim, isError=true: {forwarded}', flush=True)
        assert '只開放給' in client.tool('room_dm', 'mcp-b', fail=True, text='一般成員不能主動私訊')
        assert client.tool('room_dm', text='負責人主動私訊')['room_id'].startswith('D')
        assert '常駐' in client.tool('room_dm_read', target='mcp-b', fail=True), '不是常駐不能讀別人的私訊'
        for name, args in (('room_wake_at', {'at': '14:00', 'note': '看結果'}), ('room_wake_at_list', {}), ('room_wake_at_cancel', {'id': 'W1'})):
            assert '只有常駐能排叫醒' in client.tool(name, fail=True, **args), name
        for name, args in (('room_friends', {}), ('room_friend_send', {'friend': '小林', 'text': '你好'})):      # 寄得出去的那條在 tests/test_friends_contact.py
            assert '還沒接上朋友功能' in client.tool(name, fail=True, **args), name
        assert client.tool('room_leave', 'mcp-b')['room_id'] is None
        assert client.tool('room_who', 'mcp-b', fail=True) == '你現在不在任何房間。先 room join <房間>'
        assert client.tool('room_read', 'mcp-b', fail=True, room_id=room_id) == '你不在這間房，看不到它的內容'
        # 身分：_meta 帶的才算數；模型在 arguments 寫別人的 session 會被拒，管理工具沒有 _meta 不執行
        mine = client.tool('room_join', 'mcp-b', room_id=room_id)
        assert mine['session'] == 'mcp-b'
        spoof = client.rpc('tools/call', {'name': 'room_say', 'arguments': {'session': 'mcp-a', 'text': '冒用'},
                                          '_meta': {'threadId': 'mcp-b'}})
        assert spoof['isError'] and '不能用別的 session' in spoof['content'][0]['text'], spoof
        mixed = client.rpc('tools/call', {'name': 'room_say', 'arguments': {'text': '來源不一致'},
                                          '_meta': {'threadId': 'mcp-b', 'x-codex-turn-metadata': {'thread_id': 'mcp-a'}}})
        assert mixed['isError'] and '不一致' in mixed['content'][0]['text'], mixed
        assert client.tool('room_say', 'mcp-b', legacy=True, text='舊用戶端照舊能發言')['from'] == 'mcp-b'
        for name, args in (('room_role', {'target': 'mcp-a', 'text': 'x'}), ('room_spawn', {'room_id': room_id, 'name': 'n', 'role': 'r', 'text': 't'})):
            refused = client.rpc('tools/call', {'name': name, 'arguments': {'session': 'mcp-a', **args}})
            assert refused['isError'] and '可信的呼叫者身分' in refused['content'][0]['text'], refused
        assert all(e.get('text') != '冒用' for e in client.tool('room_read', 'mcp-b'))
        # 管理工具：一般成員（mcp-b）被核心擋；房間負責人（mcp-a 開的房）能做
        assert '只有使用者、全域角色或房間負責人能開新成員' in client.tool(
            'room_spawn', 'mcp-b', fail=True, room_id=room_id, name='新人', role='試', text='開工')
        assert client.tool('room_adopt', 'mcp-b', fail=True, room_id=room_id, target_session='nobody', account='沒有的帳號').startswith('沒有這個帳號')
        assert client.tool('room_spawn', 'mcp-b', fail=True, room_id=room_id, name='x', role='r', text='t', cwd='/') == '未知參數：cwd'
        assert '沒有獨立副本' in client.tool('room_merge', fail=True, target='mcp-b')
        assert client.tool('room_role', target='mcp-b', text='測試身分')['role'] == '測試身分'
        assert client.tool('room_off', target='mcp-b', reason='做完了')['off']
        assert not client.tool('room_on', target='mcp-b')['off']
        assert client.tool('room_create', fail=True, name='替別人開房', owner='mcp-b')     # 一般負責人不能替別人開房
        as_user('/api/global', session='mcp-a', kind='resident')
        made_room = client.tool('room_create', name='管理開的房', owner='mcp-b')
        assert made_room['owner'] == 'mcp-b'
        assert client.tool('room_host_assign', room_id=made_room['room_id'], target='user')['owner'] == 'user'
        assert client.tool('room_move', target='mcp-b', room_id=made_room['room_id'])['room_id'] == made_room['room_id']
        assert client.tool('room_hops', room_id=room_id, limit=0) is not None
        assert client.tool('room_resume', room_id=room_id) is not None
        as_user('/api/global', session='mcp-a', kind='')
        print('PASS identity bound to _meta (spoof/mismatch refused, legacy ordinary tools kept), admin tools via core checks', flush=True)
        assert client.called == EXPECTED - NOT_CALLED
        print(f'PASS {len(client.called)} of {len(EXPECTED)} tools exercised (room_quota reads real accounts, tested in tests/test_mcp_admin.py); current-room lookup and core room boundary preserved', flush=True)

        client.rpc('server/discover', error=-32601)
        client.rpc('tools/call', {'name': 'listen', 'arguments': {}}, error=-32602)
        client.process.stdin.write(b'{broken-json\n')
        client.process.stdin.flush()
        assert client.read()['error']['code'] == -32700
        client.process.stdin.write(b'[]\n')
        client.process.stdin.flush()
        assert client.read()['error']['code'] == -32600
        # Notifications must not cause tool side effects or produce replies.
        client.write({'jsonrpc': '2.0', 'method': 'tools/call',
                      'params': {'name': 'room_say', 'arguments': {'text': 'MUST-NOT-SEND'}, '_meta': {'threadId': 'mcp-a'}}})
        assert client.rpc('ping') == {}
        assert all(event.get('text') != 'MUST-NOT-SEND' for event in client.tool('room_read'))
        assert client.tool('room_dnd', fail=True, on='true') == 'on 必須是 boolean'
        print('PASS JSON-RPC errors, notification silence, ping and parameter types', flush=True)
        report['status'] = 'passed'
    finally:
        stop(mcp, eof=True)
        stop(core)
        core_log.close()
        mcp_log.close()
        report['cleanup'] = {'coreStopped': core is None or core.poll() is not None,
                             'mcpStopped': mcp is None or mcp.poll() is not None,
                             'mcpExitCode': mcp.returncode if mcp else None}
        if client:
            (base / 'transcript.json').write_text(json.dumps(client.records, ensure_ascii=False, indent=2) + '\n')
        (base / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        print('Cleanup: only recorded core/MCP children stopped; report=' + str(base / 'verification.json'), flush=True)
    assert mcp.returncode == 0, mcp.returncode
    assert not (base / 'data' / 'judge.jsonl').exists(), 'The offline MCP test ran the judge'
    assert not (base / 'mcp.stderr').read_text(), (base / 'mcp.stderr').read_text()
    print('PASS all checks; MCP exited cleanly on stdin EOF', flush=True)


if __name__ == '__main__':
    main()
