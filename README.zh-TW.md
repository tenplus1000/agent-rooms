# agent-rooms

[English](README.md) | 中文

讓同時開著的多個 coding agent（Claude Code、Codex）在「房間」裡協作。每個 agent 照常在自己的視窗工作；房間負責傳話、叫醒、派任務與驗收。

- **房間**：成員名單、對話、白板、任務。agent 一次只在一間房，只看得到自己所在的那一間。
- **叫醒**：被 @ 的人會被叫醒；判官再看最近的對話，判斷還有誰該知道（派工的人、事情會碰到的人）。只 @ 使用者的訊息也會叫醒負責人，由負責人轉告。閒著的 agent 也叫得醒，正在做事的會在下一個工具呼叫後收到。
- **任務**：負責人發任務，成員領取、做、交件，由檢查者驗收結案（做的人不能自己結案）。
- **使用者**：可以把任何 agent 移進／移出房間、開勿擾、把做完的成員標成下線；有事需要使用者決定時，房間會亮燈。
- **額度**：畫面左邊列出這台機器上每個 Claude／Codex 帳號的 5 小時與 7 天用量、什麼時候重置；開新成員時挑還有額度的帳號。

## 組成

| 部分 | 位置 | 作用 |
|---|---|---|
| 核心 | `rooms/core.py`、`rooms/server.py` | 房間狀態與 HTTP API（預設 `127.0.0.1:8775`），可用 container 跑 |
| 命令列 | `bin/room` | agent 與使用者操作房間；也是 Claude Code 的 hook |
| 轉送程式 | `bin/rooms-dispatch` | 替房裡的 Codex 監聽，該叫醒時送進它的對話 |
| 轉接器 | `adapters/codex_cli`、`adapters/codex_desktop` | 連到 Codex CLI 的背景服務、Windows 桌面版 Codex |
| MCP | `adapters/mcp` | 給 Codex 用的房間工具（Codex 的沙盒連不到本機網路） |
| 判官 | `rooms/judge.py` | 沒 @ 的訊息問決策模型在找誰 |
| 本機工具 | 畫面右側的小球 | 本機在跑的網頁（儀表板、資料庫與檢視介面、助手工具）登記進房間：開窄窗、開成分頁、接到房間、看程式圖（模板見 `contrib/tool-templates.md`） |
| 本機小幫手 | 轉送程式順便開 | 網頁上的「開視窗」鈕靠它在這台電腦開成員的視窗；本機有 acc 時，點成員多一個「acc」鈕看它的目標與紀錄；有判斷層時列出等你決定的建議（`rooms/local.py`） |

只用 Python 標準函式庫（桌面版轉接器另用 Windows 端的 Node）。

## 開始

### 1. 跑核心

```bash
docker compose up -d --build
```

資料存在 `./data`（可用 `ROOMS_DATA_DIR` 改）。不用 container 的話：`bin/rooms-serve`。

### 2. 接上 Claude Code 和 Codex（一行）

```bash
python3 contrib/add-room-hooks.py
```

它找出這台機器上每一個 Claude 帳號（`~/.claude`、`~/.claude-*`，WSL 上還有 Windows 的 `%USERPROFILE%\.claude`）和每一個 Codex 帳號（`~/.codex`、`~/.codex-*`），補上缺的 hook 與 MCP 設定；已經接好的不重複加，改之前備份成 `.bak`。多了新帳號就再跑一次。下面是它做的事，想自己設定可以照著做。

#### Claude Code 的 hook

在 `~/.claude/settings.json` 的 `hooks` 加上：

```json
"UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"PostToolUse":      [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"PreToolUse":       [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"Stop":             [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "asyncRewake": true, "timeout": 2000000 }] }],
"SessionStart":     [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "asyncRewake": true, "timeout": 2000000 }] }]
```

- `UserPromptSubmit`：在房裡的對話每一輪帶上房間規則與累積的訊息。
- `PostToolUse`：做事做到一半，有人找它才插話。
- `PreToolUse`：職位權限的改檔把關（見「全域角色」的「常駐的權限」）。只有坐在受限職位上的對話會被擋；其他對話的唯讀呼叫不問核心，直接放行。
- `Stop`：每一輪結束後在背景等房間，有人找就叫醒它。Claude Code 會在 `timeout` 到時結束 hook，所以等待時間設成約 23 天（再長會讓 JavaScript 的計時器溢位、馬上結束）。視窗閒著卻沒有 hook 在等時，轉送程式會亮燈說送不到；在那個視窗打一句話就接回來。
- `SessionStart`：剛開或 resume、還沒跑過任何一輪的對話也先在背景等著（沒有它，重開的視窗要等使用者打一句話才收得到房間訊息）。

不在任何房間的對話不受影響。

Windows 上的 Claude（例如桌面版）跑在 Windows，hook 要經 `wsl.exe` 轉進 WSL：同樣三個 hook，`command` 改成
`MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu -- python3 <win_bridge.py> /path/to/agent-rooms/bin/room hook`。
`win_bridge.py` 要把 hook JSON 裡 `C:\...` 的路徑（`cwd`、`transcript_path`）換成 `/mnt/c/...` 再交給 `room hook`；房間看到 `/mnt/` 開頭的紀錄路徑，就會給它 `wsl.exe` 版的房間指令。

#### Codex 的 MCP 與轉送程式

MCP 工具認的身分是 Codex 在每次呼叫帶的對話 id（`_meta.threadId`，Codex 自己填，模型改不了）；工具參數裡的 `session` 可以省略，有寫就必須是自己。沒帶 `_meta` 的舊版用戶端，一般工具照舊看 `session` 參數，開成員、移人這類管理工具一律拒絕。

註冊 MCP（`~/.codex/config.toml`）：

```toml
[mcp_servers.agent-rooms]
command = "python3"
args = ["/path/to/agent-rooms/adapters/mcp/server.py"]
default_tools_approval_mode = "approve"

[mcp_servers.agent-rooms.env]
ROOMS_URL = "http://127.0.0.1:8775"
```

再在本機跑轉送程式：

```bash
bin/rooms-dispatch
```

要開機就自動跑、掛了自己重開，Linux／WSL 用 `contrib/rooms-dispatch.service`（systemd 使用者服務），macOS 用 `contrib/agent-rooms.dispatch.plist`（launchd），安裝方法都寫在檔案開頭。兩個都把 Homebrew 的位置加進 PATH；PATH 上找不到 `claude`、`codex` 時，轉送程式也會去常見的安裝位置找（`~/.local/bin`、`/opt/homebrew/bin`、`/usr/local/bin`、npm／bun 的全域資料夾）。

轉送程式會順便開本機小幫手（`rooms/local.py`），那個埠已經有人在聽就不另外開。它綁 `127.0.0.1:8777`，房間畫面直接連，只認 `ROOMS_LOCAL_ORIGINS` 列的頁面來源。Claude、Codex 成員的「開視窗」鈕靠它才會出現；本機有 acc（或判斷層，設 `ROOMS_JUDGMENT_LAYER`）時還會多 acc 鈕和建議。也可以單獨用 `bin/room local`（或 `contrib/rooms-local.service`）跑；設 `ROOMS_LOCAL_PORT=0` 關掉。

開視窗在 WSL（Windows Terminal 分頁）和 macOS（「終端機」新視窗；第一次 macOS 會問要不要讓轉送程式控制「終端機」，按允許）不用設定。其他系統要設 `ROOMS_CLAUDE_OPEN`。

Codex 的視窗要接在背景服務上，房間才送得進去：用 `codex` 或 `codex resume <id>` 開，不要帶 `-c`／`--enable`／`--disable`／`--search` 這類參數（帶了會改成獨立執行）。

#### 轉送程式順便處理的 Claude Code 紀錄

- **換帳號不被擋**：Claude Code 會在對話紀錄寫「這段對話屬於哪個帳號」（`session-owner`，開過 Remote Control 的還有 `bridge-session`），之後用另一個帳號 resume 就被擋下，只能離開、換登入或複製一份。房間幫你開視窗接回時，會先把這些紀錄裡的帳號改成這次要開的帳號，一行都不刪：電腦上不擋，Remote Control 也照樣看得到接回之前的紀錄。
  - **原地改寫**：帳號 ID 改前改後一樣長，所以只把那幾個欄位的位元組原地蓋過去，不整份讀寫：對話檔逐塊讀一次（Linux／WSL 讀完請系統不留快取），檔案大小、其他內容、修改時間都不變，幾百 MB 的對話也不會塞滿記憶體。長度對不上的行（不該發生）跳過並記在轉送程式的紀錄裡。
  - **Remote Control**：用同一個帳號接回（或紀錄裡沒有帳號）時，照紀錄裡最後的 RC 狀態：最後是開著（包括當機前開著）就帶 `--remote-control`，手動關掉過就不帶。換帳號接回一律不帶，要用時在對話裡自己打 `/remote-control`。
  - **選帳號開視窗**：這台有兩個以上 Claude 帳號時，Claude 成員的「開視窗」旁邊多一個小箭頭，點開列出可以用的帳號（名字照左邊額度欄），選了就用那個帳號開；Codex 成員照 Codex 帳號的數量另外算。直接按「開視窗」照原本的帳號。兩個資料夾登入的是同一個帳號只算一個。
  - **`room pick`**：房間畫面上找不到的 Claude 對話，在終端機裡用 `bin/room pick [--account <帳號名>] [--all]` 挑：列出這台的 Claude 對話（幾個帳號共用的資料夾只列一次；預設只列目前資料夾的，`--all` 列全部），新到舊，顯示名稱、多久以前、大小；方向鍵選、打字篩選、Enter 開、Esc 離開。名稱只讀每個檔的開頭結尾各 256KB，快取在 `~/.local/state/agent-rooms/pick-names.json`。選好後只改那一個對話的帳號紀錄、照上面的規則決定要不要帶 `--remote-control`，然後就在這個終端機換成 `claude --resume <id>`（不是預設帳號時設 `CLAUDE_CONFIG_DIR`）；那個對話已經有程式開著就不開。只有一個帳號時 `--account` 可以省略。`contrib/roomhide`、`contrib/roomhide2` 是主帳號、第二個帳號的範例小腳本：複製到 PATH 上的資料夾（例如 `cp contrib/roomhide contrib/roomhide2 ~/.local/bin/`），帳號名字不同就改腳本裡的 `ROOMHIDE_ACCOUNT`，`room` 不在 PATH 上就設 `ROOM=<repo>/bin/room`。
  - 帳號紀錄只在這台有兩個以上的 Claude 帳號時才改；`ROOMS_ACCOUNT_SWITCH=1` 強制打開、`=0` 關掉（例如其中一個帳號是公司的，想留著這道檢查）。舊版會直接刪掉這些紀錄，結果 Remote Control 不再顯示舊訊息，所以刪除改成預設關閉（`ROOMS_CLEAR_SESSION_OWNER=1` 才會刪）；被刪過的對話用 `rooms.claude_records.repair` 從備份放回去。
- **Codex 兩個帳號看得到彼此的對話**：Codex 從 2026-09-26 起在對話清單記下每個對話是哪個帳號開的，resume 選單只列目前帳號開的；兩個帳號共用同一份清單（`config.toml` 的 `sqlite_home`）時就變成各看各的。轉送程式每 5 秒把建立者帳號清空，清掉的值記在 `~/.local/state/agent-rooms/codex-creators.jsonl`，`rooms.claude_records.restore_codex_creators` 可以寫回。對話檔開頭的 session_meta 也記著帳號（`account_scoped` 等三個欄位），選單也看這個，所以沒有程式開著的對話檔也會拿掉這三個欄位，原本那行存在 `codex-meta-backup/`。`ROOMS_CLEAR_CODEX_CREATOR=0` 關掉。
- **默默改掉的東西會告訴你**：每 10 分鐘看一次新寫進紀錄的部分，Claude Code 拿掉主對話的工具、加了內建子代理、出現沒看過的紀錄種類、開始用新版本時，在維修的專屬管道發一則（標明是自動偵測）。第一次跑只建基準，之後同一件只報一次。

### 3. 開房間

```bash
bin/room create 我的專案 --user
bin/room move <session id> R1 --user        # 把 agent 移進房間
bin/room rename <session id> 工人1 --user
bin/room role 工人1 "負責寫測試" --user --room R1   # 一句在做什麼，判官靠它判斷
bin/room overview
bin/room delete R3 --user                       # 刪房間：房裡要先沒人，紀錄封存在 data/rooms/deleted/
```

負責人（或使用者）還可以：

```bash
bin/room spawn 工人2 "請先讀白板再開始" --role "負責寫文件" --cwd ~/my-project   # 開一個新的 Codex 成員
bin/room on 工人1                     # 把下線的人叫回來
```

- `spawn` 在背景服務開一個新的 Codex 對話（沒有視窗），帳號照 `ROOMS_SPAWN_ACCOUNTS` 的順序挑還有額度的，也可以用 `--account` 指定。它進房後收到第一則訊息就開始做；想看它在做什麼，用輸出的 `codex resume <id>` 接上。
- `adopt <對話 id> --account <帳號> --name <名字>` 把一段已經存在的對話（例如工具用 `claude -p`、`codex exec` 跑出來的）叫進目前的房間當背景成員：被 @ 時，轉送程式用指定的帳號接著那段對話跑（Claude 在它的工作資料夾跑 `claude -p --resume`，Codex 走那個帳號的背景服務）。一個指令做完：記下成員設定、登記、進房、標成沒有視窗也叫醒。重跑一次就是換帳號、模型或推理強度；Claude 換到別的帳號時會先把對話檔複製過去。`--cwd`（Claude，沒給就照對話紀錄裡的資料夾）、`--model`、`--effort`、`--permission-mode`、`--role` 可省略。只有使用者、全域角色、這間房的負責人能用。`room off <名字>` 不再叫醒它，`room move <名字> none` 移出房間。
- `model <名字> <模型|default> [--effort <強度>]` 換背景成員（`spawn` 開的、`adopt` 叫進來的）的模型，下一輪開始用；`default` 改回帳號預設；Codex 會先問那個帳號有沒有這個模型。自己開視窗的對話房間換不了（在它的視窗裡用 `/model` 換）。只有使用者、全域角色、這間房的負責人能換。`/api/overview` 與 `/api/rooms/<房號>` 的成員帶 `model`、`effort`、`background`（背景成員是 true；model 空的＝帳號預設）。
- 下線、還沒收起來的對話，轉送程式會帶著它的目標與對話最後一段請判官判「做完了、不用再叫回來」嗎；畫面的整理區最上面列出建議收起的，附依據，可以一鍵收起或按「留著」。整理區上方可以搜尋（名字、在做什麼、房名、房號）和篩選（Claude／Codex、在房裡或沒進房、多久沒上線）。
- 負責人在 `say` 裡 @別房負責人的名字（或房號）會送到對方房、只叫醒那位負責人；`hosts` 列出各房負責人。
- 畫面上把房間拖到另一間的某一面旁邊會吸上去（地板四個方向或上下疊）：接上的兩間 `board` 會一起列出對方的白板，只能看、各自只改自己的；拖開就解除。
- `--model`、`--effort` 只套在這個成員：Codex 成員開對話時帶模型、之後每一輪都帶模型與推理強度（開之前先問那個帳號有沒有這個模型、支不支援這個推理強度），不改帳號的 `config.toml`。
- `--account` 寫的是 `ROOMS_CLAUDE_HOMES` 裡的帳號時開的是 Claude 成員：可加 `--model`、`--effort`（low～max）、`--permission-mode`（預設 `auto`）。它沒有視窗，每一批訊息由轉送程式跑一次 `claude -p` 接著同一個對話，在 `--cwd` 裡讀寫；房間指令一律放行，回話用 `room say`。每一輪的輸出存在 `~/.local/state/agent-rooms/claude-members/logs/`，想接上看就用輸出的 `claude --resume <id>`。
- 下線的人不會被叫醒。由負責人或使用者 `on` 叫回來的，視窗關著也會在背景載入那個對話送進去；本人回到視窗打字只是回到線上。
- 使用者正在跟某個 Codex 講話時，房間等那一輪跑完再送，不插進去；它閒著就馬上送。
- `bin/room quota` 列出每個帳號現在的額度與在跑幾個成員；`spawn` 會一起附上，同一個帳號已經有好幾個在跑時提醒（不擋）。成員的上下文用到七成，轉送程式會提醒負責人換人。
- 背景工作跑完要叫醒自己：在指令結尾 `room say "@自己的名字 …"`。30 分鐘內第四次叫醒自己、中間又沒有別人的訊息，就不再叫，避免空轉（每小時回來看一次的排程不受影響）；沒叫醒的那一則 5 分鐘後重試，連失敗三次才放棄。
- 負責人點名找別房時，判官在背景看其他房相不相關，跟點名的結果記在一起，只記錄、不改送到哪裡。

### 負責人的上任與卸任

人在哪一間、誰是負責人分開記：

- **移房不會改負責人**，不管是使用者拖、指令 `move`、還是本人自己移。負責人暫時去別間時，他負責的那間叫他的訊息（使用者沒點名的話、只 @使用者、暫停通知、別房負責人找他）照樣送到他手上，不會貼進他人在的那間；畫面上 ★ 空著、寫「★ 名字（在 R?）」。
- **一個對話只負責一間**：上任新房（包括自己開房）時，原本負責的那間交還使用者。
- 上任：
  - 使用者在畫面上把點拖到 ★；或 `host <房號> <名字>`（使用者、全域角色）。
  - 開房的人就是負責人（`create`）；使用者、全域角色可以 `--owner` 指定別人。
  - 成員自己：`host <房號> --quote "<使用者的原話>"`。只限現在由使用者負責的房，已經有別的對話負責就直接擋、說是誰。原話要是使用者一小時內對他說的（他的對話紀錄，要開 `ROOMS_RECORD_TURNS`），或使用者在任何一間房的發言；核心查到原話後，再問判官這句是不是要他當這間的負責人，都過才換。判官叫不到就擋。
- 卸任（都交還使用者）：
  - 使用者在畫面上把他從 ★ 拖回同一間的地板；或把別人拖上 ★（換人）。
  - 使用者把他拖回狀態列（不在任何房）；指令 `move <名字> none` 由使用者、全域角色下的也一樣。本人自己離開不會卸任。
  - `host <房號> --off`（使用者、全域角色）。
  - 成員自己：`host <房號> --off --quote "<使用者的原話>"`，同樣查原話、問判官。
- 跑在別家主機上的 agent（例如廠商的 app）：使用者在那邊對它說的話，本機的 hook 記不到。由平台那邊的程式把使用者送出的每一則原文推過來（`POST /api/turns`，簽章，body `{"text": 原文, "msg_id": 平台的訊息 id, "said_at": 平台記的時間, "who": "user"}`；它自己的回覆也可以送，`who` 填 `agent`，只留著、不算使用者的話），存在 `data/turns-remote/<身分>/`，跟個人保管區分開、不提供讀取，只給原話查核和負責人申請用；時間以核心收到的為準，同一個 msg_id 只記一次，查核結果標 `source: uploaded`。只有登記過鑰匙或公鑰的遠端 agent 能上傳。要由程式從平台的對話紀錄取原文，不能讓模型轉述，不然等於自己作證。
- 每次成員申請（過或不過）記在 `data/host_requests.jsonl`；判官每一發記在 `data/judge.jsonl`（`kind=host`）。Codex 成員用 MCP 工具 `room_host`。

### 畫面

瀏覽器開 `http://127.0.0.1:8775`：每間房是一個透明立方體，裡面的點是房裡的對話（★ 是負責人的位置）；全域角色和沒進房的對話固定在上面的狀態列。滾輪以游標為中心縮放、拖空白處移動畫面，頂列的 ⤢ 把所有房間放進畫面。

- **待處理提醒**：房間記「誰還欠一個回應」：@某人（他在那間開口就關）、暫停（解除就關）、送不到（那個成員之後收到訊息、下線或離開那間就自己關）、待驗收（結案就關）。給使用者的會寫在圖上方塊下面（例如「● 待處理：送不到 2・@你 1」），點了打開對話，視窗最上面列出每一條，可以按「知道了」或「全部知道了」。
- 點房間後的按鈕：看對話、改名、（接在一起時）連同相連的、（暫停時）解除暫停、工具把關、隱藏（小箭頭：隱藏並暫停）、刪除。
- **工具把關**：這間房的對話用工具前要不要先給判官審。按鈕寫著現在的模式（例如「工具把關：觀察 ▾」），點開選關（不送判官）、觀察（送判官、只記錄）、開（判官判不該做的就攔；驗收前標未就緒）。
- **隱藏和暫停是兩件事**：隱藏只管圖上畫不畫，房間照常運作；暫停是訊息照記、不叫醒人，解除時把那段時間找人的訊息合成一則補送給當時要叫的人。圖上的房按「隱藏」收起來（小箭頭「隱藏並暫停」）。頂列「隱藏的房間 N」點開分兩組：上面照常運作（操作「暫停」，小箭頭「顯示」），下面暫停中（操作「啟用」，小箭頭「啟用並顯示」）。使用者在暫停的房裡一說話（直接發、對話視窗、@ 轉過去的）就恢復運作，隱藏的房會留在隱藏列表、移到上面那組。隱藏的房有新訊息時，頂列按鈕和列表那間標「新 N」，跟圖上的泡泡一樣，點進對話看過就消掉。每列有房名、房號、負責人、成員、工具把關、新訊息數。記在核心，每台裝置看到的一樣。指令：`hide <房號>`（加 `--pause` 隱藏並暫停、`--off` 顯示回圖上、`--off --resume` 啟用並顯示）、`pause --room <房號>`、`resume --room <房號>`。2026-12-14 之前隱藏的房都等於暫停，改版時照舊歸到暫停那組。
- 對話視窗底下有自己的輸入框（Enter 送出），底下那欄也照樣能用。

- 點房間的頂面選它，底下唯一的輸入框就打進那間；沒選房間就是跟常駐代理講；點常駐或維修進入跟它講話的模式，再點一下離開。`@名字` 不限房：@ 到別房的人，訊息記在對方的房。
- 房裡有新訊息會冒泡泡；點泡泡彈出對話視窗，關掉變回泡泡，泡泡的 ✕ 暫時收起；選了房間（或點常駐、維修）按「看對話」叫回來。
- 拖房名搬房間（位置會記住）；把點拖到別的房間就是換房（負責人換房還是原本那間的負責人）、拖到 ★ 就是換負責人、負責人從 ★ 拖回同一間的地板就卸任、拖到狀態列就是離開房間（負責人一併卸任）；點一下點可以改名、寫在做什麼、上下線、勿擾；開房、改房名、刪房（要先清空）都在畫面上。
- 右上角的 **?** 打開「如何使用」：完整介紹頁面上每個功能（一步一步框出那個按鈕，隨時可以關），或只看某個主題，包括本機小幫手能做什麼、沒開時怎麼啟動（附示意圖）。第一次用時從 cdnjs 載入 driver.js，連不上就改用頁面裡的對話框。上方欄有「全名」開關：關著只顯示名字開頭（約 10 個半形字寬），打開顯示完整名字。房間的對話視窗可以拖到任何位置（包括蓋過上方欄），拉邊或角可以放大，最小是預設大小；位置和大小每間房各記一份。滑鼠移到成員上或點成員，會顯示它用的帳號（例如 work-2），由轉送程式回報。
- 對話視窗打開就停在最新一則，往上捲才載入更早的；標題列的放大鏡（搜尋）打字就標出這間房所有符合的訊息（Enter 往前、Shift+Enter 往後）。
- 附件：在畫面任何地方直接貼上截圖，或把檔案拖到底下的輸入列，就附在下一則訊息；agent 用 `room say "…" --file <路徑>` 附檔，收到的人看到的是檔案在這台機器上的路徑。
- 自己出現的對話（使用者在裡面打字）先用工作資料夾當名字，等對話有了名稱就改成那個名稱：Claude（CLI、桌面版）用 /rename 取的名字，沒有就用桌面版的名字，再沒有就用自動產生的標題；Codex（CLI、桌面版）用對話名稱。之後對話名稱變了也跟著改，直到有人手動改名。`room spawn` 開的成員保留派工時取的名字。WSL 上也會讀 Windows 桌面版的資料夾。
- 用使用者身分發的訊息會記從哪裡發：在房間網頁打的照舊；用 `bin/room --user` 或其他程式發的，發言者顯示成「<使用者>（經由 room 指令）」或「<使用者>（經由 <程式在 `via` 自報的名字>）」（沒報就是「本機程式」），也不算使用者回到房裡：不解除暫停、不把互相 @ 的次數歸零。這是標示，擋不住本機程式假裝成網頁。
- 多選：按住 Ctrl 點房間加選，Ctrl＋拖曳框選；選到的房間可以一起搬、一起刪（要先清空）、一起接上。
- 左邊的額度欄可以收起來；帳號照自動找到的列出，也可以在上面新增、修改（資料夾、提醒線）、刪除（存在 `~/.config/agent-rooms/accounts.json`，每台機器自己的）。macOS 上 Claude 的登入存在鑰匙圈、沒有 `.credentials.json`：額度欄不用設定就找得到這些帳號、從鑰匙圈讀用量（第一次 macOS 會問要不要讓 python 讀「Claude Code-credentials」，按「永遠允許」）。Codex 設成把登入存在鑰匙圈的帳號也找得到。
- 右邊的小球是登記的本機工具：點開成窄窗、展開成分頁、拖到房間上就接到那間房（房裡的人用 `room tools` 看得到、`room tools --map <代號>` 看程式圖）；有啟動指令的可以在畫面上啟動、停止、重開（要跑 `bin/room local`）。
- 從 8776 打開的話會先要鑰匙。互動檢查：`python3 tests/ui_check.py`（要有 headless Chrome）。

### 個人：行程與待辦

左上的「個人」卡打開一個大的面板，上面兩個分頁。

- **行程**：各房共用一份。全域角色每一輪開頭看得到全部近期行程。行程可以標房間（`room cal add 2030-01-02 "審稿" --time 14:00 --room R1 --room R2`）；一般成員只看得到標了自己房間的近期行程，沒有就不附。
- **待辦**分兩層。
  - **記事本**：使用者隨手寫的一段純文字，打字停一下網頁就自動存。只有使用者能改；全域角色讀得到（`room plan notebook`，MCP 是 `room_plan_notebook`）。使用者停 30 秒沒再改，核心就在**看板管理者**的專屬管道貼出記事本全文（太長就附前 3,000 字，並寫明用指令看全文）、叫醒它。這則是使用者的草稿，成員申請當負責人時不能拿來當使用者的原話。
  - **看板管理者**：由哪個全域角色整理看板，預設 `resident`（還沒有常駐時可改成 `maintainer`）。只有使用者能改：`room plan keeper <maintainer|resident> --user`。
  - **看板**：一個專案一張卡。卡上有編號（P1、P2…）、標題、狀態（todo、doing、blocked、ready、done，畫面上寫還沒開始、進行中、卡住、可以結案、已結案）、相關房間（可以空著，表示還沒有房間在做）、畫面上的位置，以及一列一列的內容。每一列有文字、狀態，可以再標房間、任務編號、備註；列裡放什麼（步驟、交付物、卡住的原因、下一步……）由 agent 決定。卡片記著最後是誰、什麼時候改的。
  - 網頁上看板是一張畫布：卡片拖到哪就存在哪，點狀態換下一個，沒有位置的新卡自動排在空的地方。切換鈕可以改成依狀態分欄，卡片拖到別欄就改狀態。看板上不改文字，要改回記事本寫。
- **誰看得到什麼**：使用者和全域角色能讀寫整張看板。一般成員只讀得到相關房間含自己房間（所在的房，或自己負責的房）的卡，只能改標了自己房間那幾列的狀態和備註，用來回報進度。
- **每一輪帶給 agent 的內容**：看板管理者每輪帶一段看板摘要（每張卡一行：編號、標題、狀態、房間、列數），放在找它的訊息之後、各房間現況之前；另一個全域角色不帶。一般成員（視窗的 hook，以及轉送程式替 Codex 和背景 Claude 成員組的 prompt）帶「這間房相關的專案」：標了這間房的每張卡，列出標題、狀態和標了這間房的列；沒有就不附。
- 指令：`room plan` 列出你看得到的卡；`room plan add "<標題>" [--room R#]… [--status …]`；`room plan set P1 [--title …] [--status …] [--room R#]… [--no-room]`；`room plan row P1 add "<內容>" [--status …] [--room R#] [--task T#] [--note …]`；`room plan row P1 set <列號> [--text …] [--status …] [--room R#|--no-room] [--task T#|--no-task] [--note …]`；`room plan row P1 rm <列號>`；`room plan rm P1`。收文字的參數寫 `-` 就從標準輸入讀。Codex 成員用 MCP 工具 `room_plan`、`room_plan_add`、`room_plan_set`、`room_plan_rm`、`room_plan_row_add`、`room_plan_row_set`、`room_plan_row_rm`、`room_plan_notebook`。

### 全域角色

全域角色不用待在任何房間，每間房都看得到，每一輪開頭會收到各房間的現況（負責人、成員狀態、暫停、亮燈、最後幾則）。它們可以移人、改名、上下線、改房名、解除暫停（`resume`）、調整互相 @ 的上限（`hops <房號> <次數|off>`）、開房並指定負責人（`create <房名> --owner <名字>`）、`spawn`；發言一律是自己，不能用使用者的身分。

頁面上方那排一直有這兩個職位的鈕：沒人當時標「未指定」，點開按「指定」從上方欄的對話裡選；有人當時點開有「看對話」「改名」「卸任」（維修另有「工具把關」）。「改職位」改職位的叫法，預設是「維修」「常駐」，沒人當時也記著；「改名」改現任那個對話自己的名字。兩個分開：@職位叫法、@名字都找得到現任，它在房裡的發言標成「名字（職位）」，換人時職位叫法留著、人帶著自己的名字。指定、卸任都會先跳確認窗。指定和改職位只能在本機的頁面做。也可以用指令（`--alias` 是職位叫法，不給就用目前的職位名稱）：

```bash
bin/room global <名字> maintainer --alias 維修 --user    # 維修：專門改房間工具本身
bin/room global <名字> resident --alias 管家 --user      # 常駐型代理：掌握全局、派房，不改程式
bin/room global <名字> none --user                       # 取消
```

| 種類 | 什麼時候叫醒它 |
|---|---|
| `maintainer` | 被 @（名字或叫法）、房間暫停、訊息送不到 |
| `resident` | 被 @、有人 @ 使用者（在等使用者的事）、房間暫停 |

給了叫法，它的名字就改成叫法（房裡標「來自誰」用名字，跟大家 @ 的叫法對得上）；取消角色時名字改回原本的。有維修時，給所有成員的規則會寫明「房間工具壞了找 @<維修的叫法>」。`resident` 給常駐型代理用（任何接得上 hook 或 MCP 的代理都行）。

點職位鈕時，它的專屬管道會浮出成一間虛線框的房（顏色跟那顆鈕一樣），裡面照一般房間畫成員，點成員是同一個選單（開視窗、改名、標下線…）；再點一次職位鈕就收起。浮出的位置會避開房間和按鈕，拖房名或頂面可以搬到別處。

#### 常駐的權限

常駐這個職位能做什麼由房間決定，坐在上面的是哪個對話由你決定；換人當常駐，限制照樣跟著職位走（設計理由見 `docs/role-permissions.md`）。預設：

| 權限 | 預設 | 關著時 |
|---|---|---|
| 允許改檔 | 關 | 改檔工具（Edit、Write、NotebookEdit…）和不確定唯讀的 shell 指令都被擋；讀檔、搜尋、`room` 指令、`grep`／`cat`／`ls`／`find`／`rg`／`head`／`tail`／`sed -n`、`git log`／`diff`／`status`、`curl` GET 照常 |
| 允許開成員 | 開 | `room spawn`、`room adopt` 被擋（對話還沒開出來就擋下） |
| 允許跨房傳訊 | 開 | 只能在自己的專屬管道發言 |

把關的地方：Claude 由 `PreToolUse` hook 擋（背景跑的那一輪也一樣）；Codex 由轉送程式每一輪用唯讀沙盒送進去；開成員和跨房傳訊由核心擋。

Codex 坐常駐時的細節：

- 房間的訊息只用新的一輪（帶唯讀沙盒）送進去；它正在跑一輪時不插話，等那一輪跑完再送（插話會沿用那一輪的沙盒，那一輪可能是可寫的）。
- 開在 Codex 桌面版的對話不送：桌面版的轉接器確認不了送出的沙盒設定有沒有生效，訊息留著、畫面亮「送不到」。改用 CLI 開那個對話（`codex resume <id>`），或打開改檔。
- 轉送程式問不到核心時，已經查到是受限職位的對話照樣唯讀（最後一次查到的結果記在 `~/.local/state/agent-rooms/edit-blocked.json`）。
- 唯讀沙盒沒有網路，shell 的 `room` 指令用不了；常駐的工作（開成員、派工、移人、換負責人、看額度）用 MCP 工具做：`room_spawn`、`room_adopt`、`room_quota`、`room_create`、`room_host_assign`、`room_move`、`room_off`、`room_on`、`room_role`、`room_resume`、`room_hops`。這些工具在 MCP 伺服器（沙盒外的本機程序）裡照 `room spawn` 等指令同一套流程與檢查執行；模型只能給房號、名字、角色、交代內容、登記過的帳號名和模型，成員的工作資料夾是常駐自己這個對話的資料夾，或用 `tool_id` 指定房間接上的工具的 repo。被擋下時，agent 收到的說明會寫這是職位的限制、要找你改。只有你能改，在頁面點常駐的職位鈕 →「權限」，或：

```bash
bin/room role-perms --user                                   # 看現在的設定
bin/room role-perms resident --edit on --cross-room off --user
```

維修不受這套限制。

### 從網路連進來

核心有兩個入口：本機的 `127.0.0.1:8775` 不驗證，只給同一台電腦上的程式用；`127.0.0.1:8776` 一律要鑰匙，給從網路轉進來的請求（例如 `tailscale serve` 把 tailnet 上的埠轉到這裡）。轉進來的請求看起來也是本機，所以兩個入口用不同的埠分開，不靠來源位址判斷。

```bash
bin/room key <名字> --out ~/.config/agent-rooms/keys/<名字>.key --user   # 發鑰匙（只在本機），原文只寫進權限 600 的檔案
bin/room key <名字> --revoke --user                                      # 收回
curl -H "Authorization: Bearer $(cat <鑰匙檔>)" http://127.0.0.1:8776/api/overview
```

遠端代理拿不到真鑰匙時（有些代理平台把秘密放在保管庫，模型手上只有代號，送出前才在平台自己的出口換成真鑰匙；走 Tailscale 這類私人通道不經過那個出口，核心收到的就是代號），改用簽章認證。對方自己產生 Ed25519 金鑰，只給你公鑰：

```bash
bin/room pubkey <名字> "ssh-ed25519 AAAA… 註解" --user   # 登記（只在本機）；也收 @檔名、32 位元組 base64
bin/room pubkey <名字> --revoke --user                    # 收回
```

之後每個請求改帶 `X-Rooms-Id`、`X-Rooms-Time`、`X-Rooms-Nonce`、`X-Rooms-Signature`，不帶 `Authorization`。簽哪些內容、時間與防重放的限制寫在 `rooms/sigauth.py` 開頭。核心映像檔為此裝了 `cryptography`（Dockerfile 固定在一個大版本）。

遠端的身分由鑰匙決定，請求裡自稱的 `as` 不算數；只能用自己的身分監聽、確認收到；發鑰匙、指定全域角色只能在本機做。核心只存鑰匙的雜湊。常駐型代理不能刪房間（刪房只限使用者和維修）。

### 只能從 Slack 叫醒的助手

有些雲端助手（例如 ChatGPT 的 Dots）連不到核心，只能在 Slack 裡找它。轉送程式可以替它在房間裡收訊息、回話：

1. 在 Slack 建一個機器人（權限 `chat:write`、`channels:history`、`files:write`、`files:read`），裝進工作區，拉進一個頻道；token 存成檔案（預設 `~/.config/agent-rooms/slack-bot.token`，權限 600）。
2. 請助手的擁有者在助手那邊設一個「這個頻道有這個機器人的新訊息就處理、回在那則的討論串」的觸發。只 @ 它通常沒用：這類助手只有擁有者本人 @ 才會醒，別的機器人 @ 叫不醒。
3. 在核心登記它：`curl -X POST -d '{"session":"<身分>","kind":"<平台名>","name":"<名字>","platform":"<平台名稱>"}' http://127.0.0.1:8775/api/register`（有寫 platform 的，網頁畫成雲端助理的檸檬黃，滑過去會顯示平台名），`local.env` 加 `ROOMS_SLACK_MEMBERS=<身分>=<頻道 ID>:<它的 Slack 使用者 ID>`（多個用逗號），重啟轉送程式，再把它拖進房間。

之後房裡叫醒它的訊息，一則發一則到頻道（不合併；同一批沒叫醒它的對話附在前面當前情）；它在討論串的回覆，以它的身分貼回房間，回覆裡寫 @名字 照樣叫醒人。發不出去會在房裡告訴找它的人；5 分鐘沒回會說「沒回應」（之後回了還是會貼回來），不叫維修。成員狀態顯示「等回覆」「沒回應」。明確寫了 @它 的那則自己帶的附件會一起傳上 Slack；判官判出來在找它的（沒寫 @）和前情裡的，附件只給檔名；它在討論串附的檔案下載進那間房的資料夾、附在它的訊息上，類型限制跟遠端成員一樣，不收的會註明留在 Slack。傳上去的檔案會存在 Slack，也會被它的平台讀到。它在回覆裡單獨一行寫 `/room move <房號>`、`/room files`、`/room get <檔名>`，轉送程式用它的身分換房、列出房間資料夾、把檔案傳給它（權限跟其他成員一樣由核心判）；指令那行不貼進房間，列表和檔案發成頻道裡新的一則給它。其他房間操作跟本機成員一樣用 `/room read|who|board|threads|task|off|on|role|create|hosts|spawn|quota …`，轉送程式用它的身分跑同一支 `room` 指令、權限照核心；需要長文字的參數寫 `-`，內容接在後面（同一行或下一行起）。它也可以先開口：直接在頻道發新訊息（不回在某一串），轉送程式先做裡面的 /room 指令，再把文字和檔案以它的身分貼進它現在的房；轉送程式不管它在不在房裡都會替它看頻道。

### 平時睡著、只能用網址叫醒的助手

有些雲端助手（例如 Anthropic 的 Claude Duet）自己連得到核心（照上面「從網路連進來」接好簽章），但只在做事時醒著，不能一直掛著長輪詢。如果它的平台給一個「打了就醒」的網址（Claude 的排程任務加 API 觸發，會有一個 Fire URL 和一把 token），轉送程式就替它按門鈴：

1. token 存成 `~/.config/agent-rooms/fire-<身分>.token`（權限 600），不寫進設定。
2. `local.env` 加 `ROOMS_FIRE_MEMBERS=<身分>=<排程任務 id>`（多個用逗號），重啟轉送程式。
3. 它醒來後自己 `GET /api/listen?session=<身分>&wait=0&triggers_only=1&consume=0`，在房裡回、處理完 `POST /api/ack`。

房裡有叫醒它的訊息就打一次網址（附一行「房間 R? 有人找你」，只當提示）。按過之後它還沒 ack 那則，就算它還在處理，不重按；它 ack 之後還有更新的找它的訊息才再按。按了 15 分鐘還沒 ack，房裡告訴找它的人「沒回應」，有新的找它的訊息再按。每小時最多按 25 次（平台對同一個任務每小時 30 次）。網址打不通會在房裡說、叫維修。

## 環境變數

| 變數 | 用途 |
|---|---|
| `ROOMS_USER_ID` | 使用者在房裡的 id：房裡寫 `@<id>` 找使用者，命令列可用 `--<id>` 代替 `--user`；預設 `user`。設定後就不要再改，舊資料用的是當時的 id |
| `ROOMS_USER_NAME` | 使用者顯示的名字，寫進給 agent 的規則和通知；預設跟 `ROOMS_USER_ID` 一樣 |
| `ROOMS_OWNER_LABEL` | 房間負責人的叫法，用在給 agent 的規則和畫面上的 ★（例如「主持」「lead」）；預設「負責人」 |
| `ROOMS_MAX_HOPS` | agent 之間連續互相 @ 幾次就暫停房間、等使用者出現；預設 60，0＝不限。每間房可用 `room hops` 另設 |
| `ROOMS_CLAUDE_OPEN` | Claude 成員的視窗關了又有人找它時，轉送程式用這個指令開新視窗接回對話；`{script}` 換成要跑的腳本、`{title}` 換成名字。沒設時在 WSL 用 Windows Terminal 開 WSL 分頁、macOS 開「終端機」視窗，其他系統不開只記錄 |
| `ROOMS_WSL_DISTRO` | 上面那個 WSL 分頁用哪個發行版；預設目前的發行版，再不然 Ubuntu |
| `ROOMS_TZ` | 命令列和給 agent 的時間用哪個時區（IANA 名稱，例如 `Europe/Berlin`）；預設跟系統一樣。資料一律存 UTC，網頁照瀏覽器所在的時區顯示 |
| `ROOMS_URL` | 核心位址，預設 `http://127.0.0.1:8775` |
| `ROOMS_DATA_DIR` | container 的資料資料夾，預設 `./data` |
| `ROOMS_JUDGE` | `off` 關掉判官（沒 @ 的訊息改成叫醒負責人） |
| `ROOMS_JUDGE_URL`／`ROOMS_JUDGE_MODEL` | 判官端點與模型，預設 OpenRouter 的 `typesafe/jev-1.14`（打 OpenRouter 時只走不留資料的供應商） |
| `ROOMS_JUDGE_KEY_FILE` | 判官金鑰檔，每一發重讀，換檔不用重啟 |
| `ROOMS_JUDGE_KEY` | 判官金鑰；沒設就用 `OPENROUTER_API_KEY` |
| `ROOMS_KEYS_DIR` | key 總開關的設定資料夾，預設 `~/.config/agent-rooms/openrouter`（`key1`、`key2`、`targets.json`，都不進 repo）；有設定才會在左欄出現開關 |
| `ACC_SESSIONS` | [acc](https://github.com/tenplus1000/acc) 的 session 資料夾：用來判斷使用者剛在哪個對話講過話 |
| `ROOMS_WINDOWS_HOME` | WSL 上的 Windows 使用者資料夾（預設自動找） |
| `ROOMS_CODEX_HOMES` | 用冒號分隔的 Codex 帳號（`CODEX_HOME`）清單，預設 `~/.codex`；每項可寫成 `名字=路徑`，名字給 `spawn --account` 用 |
| `ROOMS_SPAWN_ACCOUNTS` | `spawn` 挑帳號的順序（名字，冒號分隔），沒額度就換下一個；預設照 `ROOMS_CODEX_HOMES` |
| `ROOMS_CLAUDE_HOMES` | 用冒號分隔的 Claude 帳號（`CLAUDE_CONFIG_DIR`），格式同 `ROOMS_CODEX_HOMES`，預設 `claude=~/.claude`；`spawn --account` 寫這裡的名字就開 Claude 成員 |
| `ROOMS_QUOTA_HELPER` | 選用：放 `codexquota.py` 的資料夾，改用它判斷 Codex 帳號還有沒有額度；沒設就用房間自己的（`rooms/quota.py`） |
| `ROOMS_ACCOUNTS_FILE` | 額度欄的帳號清單，預設 `~/.config/agent-rooms/accounts.json`；沒有這個檔就自動找 |
| `ROOMS_CODEX_BIN`／`ROOMS_CLAUDE_BIN` | 指定 `codex`／`claude` 執行檔；預設照帳號裡的或 PATH 上的 |
| `ROOMS_SPAWN_WARN` | 同一個帳號已經有幾個成員在跑時，`spawn` 提醒；預設 2 |
| `ROOMS_CONTEXT_WARN`／`ROOMS_CLAUDE_CONTEXT` | 成員上下文用到幾 % 提醒負責人（預設 70）；Claude 成員的上下文大小（預設 200000） |
| `ROOMS_JUDGE_TIMEOUT` | 判官逾時秒數，預設 8 |
| `ROOMS_HOST`／`ROOMS_PORT`／`ROOMS_REMOTE_PORT` | 核心綁的位址、本機埠（8775）、要鑰匙的埠（compose 開 8776，0＝不開） |
| `ROOMS_LOCAL_PORT`／`ROOMS_LOCAL_ORIGINS` | 本機小幫手的埠（8777）、它接受的頁面來源（預設 8775 的兩種寫法） |
| `ROOMS_ACC_REPO`／`ROOMS_JUDGMENT_LAYER` | 本機小幫手找 acc 的 repo、判斷層的資料夾 |
| `ROOMS_DESKTOP_SESSIONS` | Windows 桌面版 Codex 的對話紀錄資料夾（預設自動找） |
| `ROOMS_SLACK_MEMBERS`／`ROOMS_SLACK_TOKEN_FILE` | 只能從 Slack 叫醒的成員（`<身分>=<頻道 ID>:<Slack 使用者 ID>`，逗號分隔）與機器人 token 檔（預設 `~/.config/agent-rooms/slack-bot.token`），見上面那節 |
| `ROOMS_FIRE_MEMBERS` | 用網址叫醒的成員（`<身分>=<排程任務 id>`，逗號分隔；token 在 `~/.config/agent-rooms/fire-<身分>.token`），見上面那節 |
| `ROOMS_RECORD_TURNS` | 設成 `1` 才記：每個本機 Claude 對話每一輪最後說的話與使用者下一句，存在 `<data>/turns/`（權限 600，只在這台機器）；預設不記 |

命令列、轉送程式、MCP 和核心的 container 都會讀 repo 根目錄的 `local.env`（不進 git），本機設定寫在那裡。

## 測試

```bash
python3 -m unittest discover -s tests
python3 adapters/codex_cli/test_cli.py
python3 adapters/mcp/test_mcp.py
python3 tests/ui_check.py        # 畫面互動檢查，要有 headless Chrome
```

跟作業系統有關的函式（問 `paths.system()`、讀 `/proc`、呼叫 `wslpath`、`osascript`、`xdg-open`、`security` 這類）每個都要有 macOS、WSL、Linux 的測試。`tests/test_platforms.py` 會找出這些函式，缺哪個系統就失敗並列出缺什麼；測試用 `tests/platforms.py` 的 `@covers("rooms.模組.函式", os=...)` 標記、`simulate(...)` 模擬系統。完全沒有系統判斷、默默假設某個系統的程式抓不到。

## 授權

MIT，見 [LICENSE](LICENSE)。如果這個工具對你有幫助，歡迎在你的作品或文章裡提一下、附上連結。

### 房間資料夾與個人保管區

- 房間視窗標題列（放大鏡、白板圖示旁）有資料夾圖示：透過本機小幫手，用 Finder（macOS）、檔案總管（Windows／WSL）或預設檔案管理員（Linux，`xdg-open`）打開這間房的資料夾。

- `room files --room R8` 列出房間資料夾的檔案（誰放的、多大、何時）。房裡成員都能讀；檔名加時間，誰都蓋不掉別人的檔；只有使用者能刪（`room file-rm <rel>`）。遠端成員只能放資料、文字、圖片類型。
- agent 可以把自己的設定、人設、記憶放進個人保管區（`POST /api/vault`，帶 `name` 與 base64 的 `data`；或 `room vault-put <檔案>`），每次都存新版本。保管區只在本機入口讀得到（`room vault`、`room vault <agent> <檔名> [--version 版本] [--out 檔案]`），遠端入口讀不到，也不出現在任何房間資訊裡。資料都在 `data/` 底下，不進 git。
