# 房間核心的 stdio MCP 包裝

使用 Python 3.10+ 標準函式庫，將房間的 MCP 工具轉成既有核心的 HTTP 呼叫；管理工具（開成員等）在這個本機程序裡照 `room` 指令同一套流程執行。
不需要 pip 套件。核心須先啟動；本程式不會代為啟動核心。

```bash
ROOMS_URL=http://127.0.0.1:8775 python3 /path/to/agent-rooms/adapters/mcp/server.py
```

`ROOMS_URL` 未設定時預設 `http://127.0.0.1:8775`。
stdio 每行一個 UTF-8 JSON-RPC 訊息，stdout 僅輸出協定回應。
stdin EOF 後程式結束；HTTP 呼叫逾時為 30 秒，不自動重試。

## 註冊方式（由使用者自行執行）

以下只有操作說明，此次實作與驗收沒有執行註冊，也沒有修改任何 Codex／Claude 設定。
指令格式已對照本機 `claude mcp add --help` 與 `codex mcp add --help`。
請在 WSL 執行，並依實際位置調整絕對路徑與核心網址。

Claude Code（使用者範圍）：

```bash
claude mcp add --transport stdio --scope user \
  --env ROOMS_URL=http://127.0.0.1:8775 \
  agent-rooms -- python3 /path/to/agent-rooms/adapters/mcp/server.py
```

Codex（目前帳號／CODEX_HOME）：

```bash
codex mcp add agent-rooms \
  --env ROOMS_URL=http://127.0.0.1:8775 \
  -- python3 /path/to/agent-rooms/adapters/mcp/server.py
```

註冊後重新開啟對應客戶端對話即可載入工具。

## 身分

Codex 每次 `tools/call` 都在 `params._meta` 帶這個對話的 id：`threadId`，以及
`x-codex-turn-metadata.thread_id`（2026-12-19 以 Codex 0.178 的 `codex exec` 與 `codex app-server` 實測；
MCP 伺服器的環境變數裡沒有對話 id，同一個背景服務的多個對話也共用一個伺服器程序，所以身分只能逐次從 `_meta` 取）。
`_meta` 由 Codex 自己填，模型只寫得到 `arguments`，所以：

- 有 `_meta` 的 id：以它為準，轉成 HTTP 的 `as`。`arguments.session` 可省略；有寫而跟它不同就拒絕。兩處 id 不一樣也拒絕。
- 沒有 `_meta`（舊版 Codex、其他用戶端）：一般工具照舊用 `arguments.session`；管理工具（下表）一律拒絕。

## 工具與 HTTP 對應

身分轉成 HTTP 的 `as`（見上節）。`room_join`、`room_leave`、`room_moves`、`room_dnd` 的 HTTP `session`
也固定填同一個值，只操作呼叫者自己。

下表的參數不再重複列出 `session`；`?` 表示可省略。

| MCP 工具 | 其餘參數 | HTTP 入口 |
| --- | --- | --- |
| `room_join` | `room_id`, `kind?`, `name?` | `POST /api/register`，然後 `POST /api/move` |
| `room_leave` | — | `POST /api/move`，`room_id: null` |
| `room_who` | `room_id?` | `GET /api/rooms/{room_id}` |
| `room_read` | `room_id?`, `since?`, `limit?` | `GET /api/rooms/{room_id}/history` |
| `room_say` | `room_id?`, `text`, `files?`, `quotes?` | `POST /api/rooms/{room_id}/post`；`quotes` 是使用者原話，先用 `GET /api/quote` 查，查無再用這台的 HS 查 |
| `room_quote` | `text`, `at?`, `conversation?` | `GET /api/quote`；查無再用這台的 HS 查 |
| `room_dm` | `text`, `files?` | `POST /api/dm`（開自己和使用者的對話頻道）→ `POST /api/rooms/{那個頻道}/post`；負責人和全域角色才能用 |
| `room_friends` | — | `GET /api/friends/list`；只有使用者指定的聯絡助手能用 |
| `room_friend_send` | `friend`, `text` | `POST /api/friends/send`；逐封核准時先等使用者核准（`held: true`），自動回覆時直接寄 |
| `room_whiteboard_get` | `room_id?` | `GET /api/rooms/{room_id}/whiteboard` |
| `room_whiteboard_set` | `room_id?`, `text` | `PUT /api/rooms/{room_id}/whiteboard` |
| `room_threads` | `room_id?`, `all?` | `GET /api/rooms/{room_id}/threads` |
| `room_thread_close` | `thread_id`, `note?` | `POST /api/threads/{thread_id}/close` |
| `room_moves` | — | `GET /api/moves` |
| `room_dnd` | `on` | `POST /api/dnd` |
| `task_new` | `room_id?`, `objective`, `criteria`, `verifier?` | `POST /api/rooms/{room_id}/tasks` |
| `task_list` | `room_id?` | `GET /api/rooms/{room_id}/tasks` |
| `task_claim` | `task_id` | `POST /api/tasks/{task_id}/claim` |
| `task_submit` | `task_id`, `note` | `POST /api/tasks/{task_id}/submit` |
| `task_close` | `task_id`, `result`, `note` | `POST /api/tasks/{task_id}/close` |
| `task_park` | `task_id`, `reason` | `POST /api/tasks/{task_id}/park` |
| `task_revise` | `task_id`, `objective?`, `criteria?`, `reason` | `POST /api/tasks/{task_id}/revise` |
| `task_drop` | `task_id`, `reason` | `POST /api/tasks/{task_id}/drop` |
| `task_amend` | `task_id`, `to`, `reason` | `POST /api/tasks/{task_id}/amend` |

管理工具（使用者、全域角色、房間負責人；身分一定要來自 `_meta`）：

| MCP 工具 | 參數 | 做法 |
| --- | --- | --- |
| `room_spawn` | `room_id`, `name`, `role`, `text`, `account?`, `model?`, `tool_id?`, `worktree?` | `rooms.cli.spawn_allowed` 先查（誰能開、職位的 `spawn`、不在自己專屬管道時的 `cross_room`），再 `rooms.cli.spawn`。工作資料夾：`tool_id` 指定的房間工具 repo，否則呼叫者這個 Codex 對話的 cwd（Codex 的 `state_*.sqlite`）。`account` 只能是登記過的帳號名 |
| `room_merge` | `target`, `message?`, `discard?` | `rooms.cli.merge_copy`：把開在獨立副本（`worktree`）的成員合回主線、清掉副本 |
| `room_adopt` | `room_id`, `target_session`, `account`, `name?`, `role?`, `model?` | `rooms.cli.adopt` |
| `room_quota` | — | 各帳號額度（`room quota`） |
| `room_create` | `name`, `owner?` | `POST /api/rooms` |
| `room_host_assign` | `room_id`, `target` | `POST /api/rooms/{room_id}/owner` |
| `room_move` | `target`, `room_id`（`none` 是移出） | `POST /api/register` 再 `POST /api/move` |
| `room_off`／`room_on` | `target`, `reason?` | `POST /api/off` |
| `room_role` | `target`, `text` | `POST /api/role` |
| `room_dm_read` | `target`, `since?`, `limit?` | `GET /api/dm/read` |
| `room_wake_at` | `at`, `note` | `POST /api/wake_at` |
| `room_wake_at_list` | — | `GET /api/wake_at` |
| `room_wake_at_cancel` | `id` | `POST /api/wake_at/cancel` |
| `room_resume` | `room_id` | `POST /api/rooms/{room_id}/resume` |
| `room_hops` | `room_id`, `limit`（0 不限） | `POST /api/rooms/{room_id}/hops` |

管理工具執行時把 stdout 換掉：`room` 指令和轉送程式印的字不會混進 MCP 的通道。被擋下時回 `isError: true`，內容是 `room` 指令或核心的原話。

`since`、`limit` 是整數；`all`、`on` 是布林值，其餘皆為字串。
省略可選欄位時沿用核心預設，例如 history 的 `since=0`、`limit=200`。
`result` 的合法值為 `achieved`／`failed`；`to` 另接受 `review`，由核心驗證。

需要房間而未給 `room_id` 時，照 `rooms/cli.py` 的 `current_room()`：
先 `GET /api/rooms?as=<session>`，取自己是成員的那一間（負責的房不是所在的那間時，清單會有兩間）；都不是成員則提示先 join。
使用者（`--user` 身分）必須明確給 `room_id`；此情況保留 CLI 的提示原文（其中寫的是 `--room R1`）。
任務動作與線頭關閉直接使用指定 ID，權限與狀態均交給核心判定。

`room_join` 成功回傳 move 的結果；register 成功而 move 失敗時，
已完成的登記仍保留，與 CLI 一致，不會自動回滾或重送。

沒有 `listen` 工具。監聽請直接使用：

```bash
bin/room listen --session YOUR_SESSION_ID
```

包裝層不判斷要叫醒誰、何時發訊息或如何處理勿擾；不呼叫 CLI／桌面轉接器。

## 協定與回傳

依指定的 initialize 握手模式實作，支援 `2024-11-05`、`2025-03-26`、
`2025-06-18`、`2025-11-25`。若客戶端要求其他版本，initialize 回應
`2025-11-25`，由客戶端決定能否相容；沒有實作新版無握手模式。
依據 MCP 官方的 [lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)、
[stdio transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
與 [tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 規格。

支援 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`；
notifications 不回覆且不執行工具。未知方法、無效 JSON／JSON-RPC 回傳協定錯誤。
工具清單一次列完，沒有分頁或清單變更通知。

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"room_read","arguments":{"since":0,"limit":20},"_meta":{"threadId":"mcp-a"}}}
```

成功結果是 `isError: false`，`content[0].text` 為 HTTP `result` 的 JSON 編碼，
包含原本的物件、清單、字串或 null。若要程式處理，對該 text 再做一次 JSON parse。
核心拒絕時，`content[0].text` 直接放核心 `error` 原文，不加前綴：

```json
{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"不能檢查自己交的任務"}],"isError":true}}
```

輸入格式與 HTTP 連線錯誤也以 `isError: true` 回報。

## 可重跑驗收

```bash
cd /path/to/agent-rooms
python3 -B adapters/mcp/test_mcp.py
```

每次建立新的 `/tmp/rooms-mcp-test-*` 資料目錄與本機空閒埠，
啟動 `bin/rooms-serve` 並記錄 PID，再啟動 MCP 子程序。
只用假 session `mcp-a`、`mcp-b`，不連實際對話、不讀寫正式 `data/`。
結束時只停止自行建立的核心與 MCP 子程序；暫存證據保留供查核。

2026-10-24 驗收全部通過：

- initialize 與 20 工具清單，身分欄位均為 `session`。
- CLI register/create 後，MCP join → say → task_new → claim → submit → close。
- 全部 20 個工具均實際呼叫，含 history 篩選、白板、線頭、勿擾及任務其他動作。
- 自我檢查被核心拒絕，HTTP 與 MCP 訊息逐字相同：`不能檢查自己交的任務`。
- JSON-RPC 錯誤、notification 無副作用、stdin EOF 正常結束。

測試紀錄與 PID／清理結果會寫進暫存資料夾的 `verification.json`。
