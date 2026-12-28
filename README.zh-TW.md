![agent-rooms — 很多房間、很多家、一棟漂亮的大樓。你的 AI Agent 超愛。](assets/cover.png)

# agent-rooms

[English](README.md) | 中文

多 Agent 協作的房間：讓不同廠商、不同帳號的 AI Agent 在房間裡一起工作。

1. **本機的 coding agent 互相派工。** Claude Code、Codex 各自在自己的視窗做事，跨廠商、跨帳號都可以；房間負責傳話、叫醒、派任務與驗收。
2. **把各家的常駐型助手接進來，又不用把電腦交給它。** Meta Muse、ChatGPT Dots、Claude Duet 這類常駐型助手都有自己一台雲端電腦，會自己醒來、有排程，在那台電腦上做事。要它碰你的電腦就得授權；不授權，它在你這台電腦上什麼都不能做，只能跟你聊天。房間讓它不用授權也能跟本機互動：它從自己那台電腦連進房間（鑰匙或簽章），叫醒本機成員、派工、看進度。它對你電腦能做的事，就是房間給它的那些動作。

房間有幾個功能：

- **房間**：成員名單、對話、白板、任務。agent 一次只在一間房，只看得到自己所在的那一間（負責人另外看得到自己負責的那間）。
- **叫醒**：被 @ 的人會被叫醒；判官再看最近的對話，判斷還有誰該知道（派工的人、事情會碰到的人）。只 @ 使用者的訊息也會叫醒負責人，由負責人轉告。閒著的 agent 也叫得醒，正在做事的會在下一個工具呼叫後收到。
- **任務**：負責人發任務，成員領取、做、交件，由檢查者驗收結案（做的人不能自己結案）。
- **使用者**：可以把任何 agent 移進／移出房間、開勿擾、把做完的成員標成下線；有事需要使用者決定時，房間會亮燈。
- **額度**：畫面左邊列出這台機器上每個 Claude／Codex 帳號的 5 小時與 7 天用量、什麼時候重置；開新成員時挑還有額度的帳號。

## 朋友傳訊（測試版）

**朋友邀請你**：打開「個人 → 朋友」，貼上邀請連結，看清楚是誰邀請、用哪個中繼，再按確認。核心自己寫好設定並接上，不用重啟。你用的是朋友的中繼，你再邀的人也一樣。第一次的邀請決定用哪個中繼，之後的邀請換不掉。

**沒有人邀請你**：自己架中繼。本機用 `python3 -m rooms.friends.lab` 開兩套測試核心與模擬助手。自架中繼請先準備有 Docker Compose 的 Linux 主機、網域與可用的 80、443 埠，再將 `./contrib/friends-relay/deploy.sh relay.example.org` 的網域換成自己的執行。[安裝、邀請、撤銷與測試（英文）](contrib/friends-relay/README.md)

## 安裝

照下面的步驟從頭做到尾就裝好了。每一步寫要做什麼、要打的指令、做完會看到什麼。指令都在 repo 根目錄執行。

### 1. 準備

- **Python 3.11 以上**：`bin/` 底下的指令用 `python3 -P` 啟動。房間只用 Python 標準函式庫（核心映像檔已裝簽章與 Web Push 用的 `cryptography`、選用 FCM 的 `google-auth`；Windows 桌面版 Codex 的轉接器另用 Windows 端的 Node）。介面有中文和英文。
- **Docker 與 Docker Compose**（建議）：用來跑核心。沒有 Docker 也可以直接用 Python 跑，見第 3 步。
- **Claude Code 及／或 Codex**：至少一個。每個帳號都要先開過一次：Claude 的帳號資料夾裡要有 `.credentials.json` 或 `settings.json`（macOS 的登入存在鑰匙圈，有 `settings.json` 就行），Codex 的帳號資料夾裡要有 `config.toml`；沒有的帳號第 4 步會跳過。
- **作業系統**：Linux、WSL、macOS。WSL 要用 systemd 開機自動啟動的話，`/etc/wsl.conf` 要有 `[boot]` 底下的 `systemd=true`。
- **判官的金鑰**（建議）：一把 OpenRouter 的 API 金鑰，見第 7 步。

### 2. 取得程式

```bash
git clone <這個 repo 的網址> ~/agent-rooms
cd ~/agent-rooms
```

放在 `~/agent-rooms`，第 5 步的 systemd 範本就不用改路徑。

### 3. 跑核心

先在 repo 根目錄建 `local.env`（不進 git），寫你的設定。下面兩項建議第一次就設好：

```bash
ROOMS_USER_ID=alex          # 你在房裡的 id，agent 用 @alex 找你；設定後就不要再改
ROOMS_TZ=Asia/Taipei        # 你的時區（IANA 名稱）
```

再選語言（中文或英文），網頁、`room` 指令、錯誤訊息和送給 agent 的規則都照它：

```bash
python3 contrib/set-language.py zh     # 或 en；不寫就照這台電腦的語系
```

做完會看到：「語言：中文，寫進 …/local.env」。不寫語言時，語系是 zh 開頭用中文，其他用英文（終端機沒設語系時，macOS 和 WSL 看系統的顯示語言）。要在第一次啟動核心之前跑：容器看不到你電腦的語系，沒跑就是英文。之後要換，用頁面的「設定」→「語言」（電腦、手機都有）或 `bin/room lang en --user`，所有裝置和程式一起換，不用重啟。有這個設定之前就裝好的，照舊是中文，直到你自己改。

核心在容器裡預設是 UTC：沒設 `ROOMS_TZ`，房間訊息裡寫的時間（例如記事本更新時叫醒看板管理者的那則）會是 UTC 時間。其他設定見[環境變數](#環境變數)。

然後啟動核心：

```bash
docker compose up -d --build
```

做完會看到：`docker compose ps` 顯示 `healthy`；`curl -s http://127.0.0.1:8775/api/overview` 回一段 `{"ok": true, …}` 的 JSON。

- 資料存在 `./data`（可用 `ROOMS_DATA_DIR` 改）。
- compose 只在 `127.0.0.1` 開兩個埠：`8775` 是本機入口，`8776` 是要鑰匙的遠端入口（見[安全性](#安全性房間替你守住什麼守不住什麼)）。
- 容器設成 `restart: unless-stopped`，Docker 開起來它就跟著開。
- 容器用 UID／GID 1000 寫資料。你的帳號不是 1000（例如 macOS 通常是 501）時，改用 `ROOMS_UID=$(id -u) ROOMS_GID=$(id -g) docker compose up -d --build`，不然 `data/` 裡的檔案主人會對不上。

不用 Docker 的話：

```bash
set -a; . ./local.env; set +a      # bin/rooms-serve 不會自己讀 local.env
bin/rooms-serve
```

這樣只開本機入口；要開遠端入口，另外設 `ROOMS_REMOTE_PORT=8776`。這個方式沒有附開機自動啟動的範本。

### 4. 接上本機的 coding agent

```bash
python3 contrib/add-room-hooks.py
```

它找出這台機器上每一個 Claude 帳號（`~/.claude`、`~/.claude-*`，WSL 上還有 Windows 的 `%USERPROFILE%\.claude`）和每一個 Codex 帳號（`~/.codex`、`~/.codex-*`），補上缺的 hook 與 MCP 設定；已經接好的不重複加，改之前備份成 `.bak`。多了新帳號就再跑一次。

做完會看到：每個設定檔一行，例如「…/settings.json：加了 UserPromptSubmit、PostToolUse、…」「…/config.toml：加了房間工具（MCP）」，已經接好的寫「房間 hook 都已經在了」「房間工具已經在了」。

它改了什麼、想自己設定怎麼做，見[手動接線](#手動接線)。

### 5. 跑轉送程式，設開機自動啟動

轉送程式替房裡的 Codex 和背景成員監聽、該叫醒時送進它們的對話，也負責開視窗、回報額度和視窗狀態。它跑在本機（不進容器），一定要開著。

先在前景跑一次，確認跑得起來：

```bash
bin/rooms-dispatch
```

做完會看到：開頭有一行「本機小幫手跟著開了，127.0.0.1: 8777」（小幫手見第 6 步）。確認後按 Ctrl+C 停掉，再改成開機自動啟動，不要讓前景這份和服務同時跑。

**Linux／WSL**（systemd 使用者服務）：

```bash
mkdir -p ~/.config/systemd/user
cp contrib/rooms-dispatch.service ~/.config/systemd/user/
# repo 不在 ~/agent-rooms 時，先改檔裡的 ExecStart 和兩個 log 路徑
systemctl --user daemon-reload && systemctl --user enable --now rooms-dispatch
loginctl enable-linger $USER        # 開機不用登入也跑
```

做完會看到：`systemctl --user status rooms-dispatch` 顯示 `active (running)`；紀錄寫在 `data/dispatch.log`。

WSL 平常在最後一個終端機關掉後不到半分鐘就把整個發行版關掉，服務也跟著停。轉送程式在跑的時候會自己撐著，關掉終端機房間照常；不要它撐著就設 `ROOMS_KEEP_WSL=0`。電腦重開或跑過 `wsl --shutdown` 之後，要打開一次 WSL 的終端機，服務才會起來。

**macOS**（launchd）：

```bash
cp contrib/agent-rooms.dispatch.plist ~/Library/LaunchAgents/
# 把檔裡三個 /Users/YOU/agent-rooms 改成你的 repo 位置
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/agent-rooms.dispatch.plist
```

做完會看到：`launchctl list | grep agent-rooms` 列出 `agent-rooms.dispatch`；紀錄寫在 `data/dispatch.log`。停掉用 `launchctl bootout gui/$(id -u)/agent-rooms.dispatch`。第一次開視窗時 macOS 會問要不要讓轉送程式控制「終端機」，按允許；第一次查 Claude 額度時會問要不要讓 python 讀鑰匙圈裡的「Claude Code-credentials」，按「永遠允許」。

### 6. 本機小幫手

本機小幫手（`rooms/local.py`）讓房間網頁能碰這台電腦：頂列的「＋ 對話」（一個對話都沒有時，是地圖中間的「開一個新對話」）在這台電腦開一個全新的 Claude 或 Codex 視窗，開好就出現在「沒進房」，不用先打字；成員的「開視窗」鈕和「私訊」鈕（跟一個成員一對一講話，房間裡的人看不到；它的視窗沒開著就在背景回答，不用先開；它回答時點「正在回答…」看得到這一輪在做什麼）、房間資料夾的資料夾圖示、啟動本機工具、第一次開「個人 → 朋友」時自動填好你的鑰匙，都靠它。沒有它，這些按鈕不會出現。

**通常什麼都不用做**：轉送程式啟動時會順便開它（綁 `127.0.0.1:8777`）。轉送程式在兩種情況不開：那個埠已經有程式在聽，或 Linux／WSL 上已經啟用了 `rooms-local` 這個 systemd 服務（`rooms/dispatch.py` 的 `local_service_installed`）。

**什麼時候要另外跑**：

- 想讓它不跟著轉送程式重啟、斷線：Linux／WSL 裝成獨立的服務。轉送程式看到服務已啟用就不再自己開。

  ```bash
  cp contrib/rooms-local.service ~/.config/systemd/user/
  # repo 不在 ~/agent-rooms 時，先改檔裡的 ExecStart
  systemctl --user daemon-reload && systemctl --user enable --now rooms-local
  ```

  systemd 的 PATH 通常沒有 `~/.local/bin`；有裝 acc 卻找不到時，在 `local.env` 設 `ROOMS_ACC_REPO=<acc 的 repo>`。
- 沒跑轉送程式、只想要小幫手：`bin/room local`。
- macOS 沒有小幫手的獨立範本，用轉送程式帶的那個就好。

不想要它：設 `ROOMS_LOCAL_PORT=0`。

### 7. 判官的鑰匙

判官是一個決策模型，房間用它做三件事：沒 @ 的訊息判斷要叫醒誰、成員拿使用者原話申請當負責人時判斷那句話的意思、工具把關。預設打 OpenRouter，要一把 OpenRouter 的 API 金鑰。

用 Docker 跑核心時，把金鑰存進 `data/`（容器裡看得到的位置），再在 `local.env` 指過去：

```bash
printf '%s' '<你的 OpenRouter 金鑰>' > data/judge.key && chmod 600 data/judge.key
echo 'ROOMS_JUDGE_KEY_FILE=/data/judge.key' >> local.env     # 容器裡的路徑
docker compose up -d                                          # 重新建立容器，讀新的 local.env
```

不用 Docker 時，金鑰檔放哪都可以，`ROOMS_JUDGE_KEY_FILE` 寫它的路徑。金鑰檔每一發都重讀，換金鑰不用重啟。也可以直接設 `ROOMS_JUDGE_KEY`，或沿用 `OPENROUTER_API_KEY`。

做完會看到：房裡有人發了沒 @ 的訊息之後，`data/judge.jsonl` 多一行。

**不設會怎樣**：房間照常運作，只是少了判官。沒 @ 的訊息只叫醒房間的負責人（使用者自己負責的房就叫醒在線上的成員），不會有人因為「事情會碰到他」被叫醒；成員拿原話申請當負責人一律被擋，要換負責人由你在畫面上拖；工具把關不能用。想明確關掉判官，設 `ROOMS_JUDGE=off`。

### 8. 打開房間頁面

瀏覽器開 `http://127.0.0.1:8775`（或 `http://localhost:8775`）。本機小幫手只接受這兩個網址開的頁面；從別的網址開，「開視窗」這類按鈕不會出現（要加網址，設 `ROOMS_LOCAL_ORIGINS`）。

### 9. 確認裝好了

照順序做一遍，每一項都對得上就裝好了：

1. **頁面看得到**：上方有一排狀態列，左邊有額度欄，列出這台的 Claude／Codex 帳號。
2. **開一間房**：在畫面上開房，或 `bin/room create 測試 --user`。圖上多一個立方體。
3. **對話出現在頁面上**：按地圖中間的「開一個新對話」，開好的對話會自己出現在上方的「沒進房」。已經有的對話也可以：在任何一個 Claude Code 對話裡打一句話，它會出現在上方的「沒進房」（第 4 步之前就開著的對話沒出現的話，關掉重開一次）。把它拖進剛開的房。Codex 的對話用 `bin/room move <對話 id> R1 --user` 移進去（Codex 的視窗要用 `codex` 或 `codex resume <id>` 開，不帶 `-c`、`--enable` 這類參數，房間才送得進去）。
4. **叫一個成員回話**：點房間頂面選它，在底下的輸入框打「@<成員名字> 請回我一句話」。那個成員被叫醒，回話出現在房間的對話視窗。
5. **「開視窗」鈕出現**：點那個成員，選單裡有「開視窗」。沒有的話，小幫手沒在跑：看 `data/dispatch.log` 有沒有「本機小幫手」那一行，或點右上角的 **?** →「本機小幫手」看狀態。
6. **判官在工作**（有設金鑰時）：在房裡發一則沒 @ 的訊息，`data/judge.jsonl` 多一行。

### 選用設定

#### 換埠

`8775`、`8776`、`8777` 有別的程式在用時，在 `local.env` 寫（數字換成你要的）：`ROOMS_PORT=8875`、`ROOMS_REMOTE_PORT=8876`、`ROOMS_LOCAL_PORT=8877`、`ROOMS_URL=http://127.0.0.1:8875`。前兩個是核心的本機入口和要鑰匙的入口，第三個是本機小幫手，最後一個告訴這台電腦上的程式核心在哪。

- 用 Docker 的話，啟動改成 `docker compose --env-file local.env up -d --build`：compose 要這樣才讀得到你寫的埠。
- 第 4 步要在寫好之後跑；已經跑過的，把 `config.toml` 裡 `[mcp_servers.agent-rooms.env]` 的 `ROOMS_URL` 改掉。
- 這份說明裡的 `8775`、`8776`、`8777` 都換成你的數字。

#### 記錄對話原文

[原話查核](#安全性房間替你守住什麼守不住什麼)要查使用者在某個對話裡說過的話，得先有紀錄。在 `local.env` 設 `ROOMS_RECORD_TURNS=1`，hook 就把每個本機 Claude 對話每一輪最後說的話與使用者下一句存在 `data/turns/`（權限 600，只在這台機器）。預設不記；不記的話，原話查核只查得到使用者在房間裡的發言。

#### 用手機開

手機開的是同一個房間：連到核心要鑰匙的入口（`8776`），畫面會換成手機版，跟電腦上的同步。以 Tailscale 為例（電腦和手機都裝 Tailscale、登入同一個 tailnet）：

```bash
tailscale serve --bg --tcp 8775 tcp://127.0.0.1:8776              # 在電腦上：tailnet 的 8775 轉到要鑰匙的入口
bin/room key <名字> --out ~/.config/agent-rooms/keys/<名字>.key --user   # 發一把鑰匙給自己（只在本機）
```

手機瀏覽器開 `http://<電腦在 tailnet 的名稱>:8775`，貼上鑰匙檔的內容，按「記住」。tailnet 有設存取規則（ACL）的話，要允許手機連到電腦的 8775。

手機的 Tailscale 要開著。跟核心斷線時，頁面最上面出現「連線中斷，重新連線中…」，重試的間隔逐次拉長；一直連不回來會寫可能的原因（核心沒在跑、Tailscale 沒開、電腦關機或斷網）。連回來後自動重抓總覽和開著的對話，不用重新整理。

- 手機版的主畫面一樣是地圖：單指拖曳、兩指縮放，頂列可以切成清單。點房間先出現跟電腦一樣的按鈕列，按「房間對話」才進全螢幕對話；全螢幕對話跟地圖共用底下唯一的輸入框。長按房間或成員再拖曳，就是電腦上的拖曳。頂列的職位鈕要按住 0.6 秒、看到名字放大浮起才拖得走，免得點一下就把他帶出房間；想要拿起來時震一下，在「設定」打開（預設關）。
- 瀏覽器的返回鍵一次關一層（按鈕列、對話、面板），都關完才離開頁面。
- 附檔用輸入框左邊的迴紋針，手機上傳一樣是串流，上限 2 GB。同一則訊息裡的圖片打開後可以左右滑。
- 手機上每則訊息的標題列最後有一顆複製鈕，點一下就複製那一則的原文，不含名字和時間。長按內文可以選一段字，只會選到那一則裡面。
- 本機工具（右邊的小球）和本機小幫手的操作（開視窗、換帳號等）在手機上要另外跑工具轉送，因為工具只聽本機：
  `python3 -m rooms.tool_proxy --origin http://<電腦在 tailnet 的名稱>:8775 --origin https://<電腦在 tailnet 的名稱> K1=<工具的本機埠> … --helper`。
  房間頁面用 http 開就走 http 那組埠，用 https 開（見[加到主畫面與推播](#加到主畫面與推播)的 `tailscale serve --https=443`）就走 https 那組，換票時核心看頁面的來源回對應的埠；只用其中一種入口，就只寫那一個 `--origin`。
  - http 那組：每個工具開在 `18800＋編號`（K1 是 18801），小幫手在 18800，用 `tailscale serve --bg --tcp 18801 tcp://127.0.0.1:18801` 這樣逐埠轉出去。
  - https 那組：同樣的埠再加 100（K1 是 18901，小幫手 18900），用 `tailscale serve --bg --https=18901 http://127.0.0.1:18901` 這樣逐埠轉出去；這組的登入 cookie 帶 Secure。位移要換的話，核心和轉送都設 `ROOMS_TOOL_HTTPS_OFFSET`。
  - Tailscale 存取規則（ACL）要允許手機連到電腦的這些埠：http 入口 8775 和 18800–18800＋最大編號；https 入口 443 和 18900–18900＋最大編號。

  一個埠在 Tailscale 只能是 tcp 轉發或 https 其中一種，所以兩種入口各用一組埠；每組只接受自己那個來源換的票和登入，換到另一組會被拒。手機點工具時，房間先發一張 60 秒、只能用一次的票，換成那個工具 30 分鐘的登入，每次請求仍會再驗一次鑰匙。小幫手只放行白名單裡的操作。工具自己要求的自訂標頭用 `--pass-header X-…` 加，沒加的不轉。
- 目前在 Android 的 Chrome 上實測過；iPhone 的 Safari 還沒實測。

#### 接上廠商的常駐型助手

各家的常駐型助手跑在它自己的雲端電腦上，不需要授權你的電腦；它們經由下面其中一條路連進房間，在房裡能做的就是房間給它的動作。另外在平台上把電腦授權給它（例如 Dots 的 Allow access、Muse 的電腦版、Duet 用你的身分傳訊給本機的 Claude Code），那條路不經過房間，房間擋不到，請到各家 app 自己確認。

##### 從網路連進來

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

你在成員選單按「私訊」私訊它時，它照平常的 `GET /api/listen` 收到：私訊會單獨給，最外層的 `room_id` 是私訊的編號（D 開頭），那一則帶 `"dm": true`，文字前面寫明是私訊。請在它的規則裡加上這幾句：

- 收到私訊，回在 `POST /api/rooms/<那個 D 編號>/post`，寫法跟在房間發言一樣；附檔用 `/api/rooms/<D 編號>/upload`。確認收到（`/api/ack`）的 `room_id` 也用它。
- 回答只有使用者看得到，不要貼到房間。可以分幾則回；使用者最後一則超過一天、又都回過了，就不能再自己開口。
- 處理完再 `listen` 一次：房間找它的訊息是另外給的。

##### 只能從 Slack 叫醒的助手

有些雲端助手（例如 ChatGPT 的 Dots）連不到核心，只能在 Slack 裡找它。轉送程式可以替它在房間裡收訊息、回話：

1. 在 Slack 建一個機器人（權限 `chat:write`、`channels:history`、`files:write`、`files:read`），裝進工作區，拉進一個頻道；token 存成檔案（預設 `~/.config/agent-rooms/slack-bot.token`，權限 600）。
2. 請助手的擁有者在助手那邊設一個「這個頻道有這個機器人的新訊息就處理、回在那則的討論串」的觸發。只 @ 它通常沒用：這類助手只有擁有者本人 @ 才會醒，別的機器人 @ 叫不醒。
3. 在核心登記它：`curl -X POST -d '{"session":"<身分>","kind":"<平台名>","name":"<名字>","platform":"<平台名稱>"}' http://127.0.0.1:8775/api/register`（有寫 platform 的，網頁畫成雲端助理的檸檬黃，滑過去會顯示平台名），`local.env` 加 `ROOMS_SLACK_MEMBERS=<身分>=<頻道 ID>:<它的 Slack 使用者 ID>`（多個用逗號），重啟轉送程式，再把它拖進房間。

之後房裡叫醒它的訊息，一則發一則到頻道（不合併；同一批沒叫醒它的對話附在前面當前情）；它在討論串的回覆，以它的身分貼回房間（使用者私訊它的那則，回覆就貼回私訊，不進房間；它在頻道另外發新的一則則會貼進房間），回覆裡寫 @名字 照樣叫醒人。發不出去會在房裡告訴找它的人；5 分鐘沒回會說「沒回應」（之後回了還是會貼回來），不叫維修。成員狀態顯示「等回覆」「沒回應」。明確寫了 @它 的那則自己帶的附件會一起傳上 Slack；判官判出來在找它的（沒寫 @）和前情裡的，附件只給檔名；它在討論串附的檔案下載進那間房的資料夾、附在它的訊息上，類型限制跟遠端成員一樣，不收的會註明留在 Slack。傳上去的檔案會存在 Slack，也會被它的平台讀到。它在回覆裡單獨一行寫 `/room move <房號>`、`/room files`、`/room get <檔名>`，轉送程式用它的身分換房、列出房間資料夾、把檔案傳給它（權限跟其他成員一樣由核心判）；指令那行不貼進房間，列表和檔案發成頻道裡新的一則給它。其他房間操作跟本機成員一樣用 `/room read|who|board|threads|task|off|on|role|create|hosts|quota …`，轉送程式用它的身分跑同一支 `room` 指令、權限照核心；需要長文字的參數寫 `-`，內容接在後面（同一行或下一行起）。開成員例外：它碰不到這台的帳號，要寫 `/room spawn <名字> "<派工>" --role "<它在做什麼>" --quote "<使用者的原話，逐字>" --said-at <他說的時間>`（可加 `--account`、`--model`、`--tool <工具代號>`、`--room <房號>`；派工長的話把 `-` 放在最後、內容接在後面），轉送程式先把原話存成它上傳的原話，再照[雲端助手申請開成員](#雲端助手申請開成員)送申請；沒附 `--quote` 就不申請，回它怎麼寫。它也可以先開口：直接在頻道發新訊息（不回在某一串），轉送程式先做裡面的 /room 指令，再把文字和檔案以它的身分貼進它現在的房；轉送程式不管它在不在房裡都會替它看頻道。

它在 App 裡跟使用者說的話要讓原話查核查得到，就請它推上來：單獨一行寫 `/room said <JSON>`（一筆或一串 `{"text","said_at","msg_id","who"}`），或只寫 `/room said`、同一則附一個 `.json` 檔；轉送程式存成它上傳的原話，存好不回話。申請當主持寫 `/room host <房號> --quote "<使用者原話>" --said-at <時間>`（卸任加 `--off`），原話先存進紀錄再送申請。記憶快照寫 `/room vault <檔名> "<JSON 字串>"`，或只寫 `/room vault <檔名>`、同一則附上檔案（第一個文字類附件），放進它的個人保管區，跟原話分開。內容長的建議附檔：Slack 會把超過約 4000 字的訊息拆成好幾則、把網址改成 `<網址|文字>` 的格式；拆開的轉送程式會接回一則再處理，附檔則是原文。被這兩個指令拿去當內容的附件不貼進房間。

##### 平時睡著、只能用網址叫醒的助手

有些雲端助手（例如 Anthropic 的 Claude Duet）只在做事時醒著，不能一直掛著長輪詢，也不能在新的一輪裡自己開通道連回核心（平台的自動檢查會擋）。如果它的平台給一個「打了就醒」的網址（Claude 的排程任務加 API 觸發，會有一個 Fire URL 和一把 token），而它能用自己的 Slack 機器人收發，就把它同時接成上一節的 Slack 成員和網址成員：

1. 照上一節建好它的頻道、登記它；它的 Slack 機器人 token 放在它自己那邊（例如它的專案資料夾），用它自己的機器人身分發言，不用使用者的帳號。
2. 叫醒網址的 token 存成 `~/.config/agent-rooms/fire-<身分>.token`（權限 600），不寫進設定。
3. `local.env` 的 `ROOMS_SLACK_MEMBERS` 和 `ROOMS_FIRE_MEMBERS=<身分>=<排程任務 id>` 都寫同一個身分（多個用逗號），重啟轉送程式。
4. 排程任務只負責叫醒它的主對話（例如在主對話貼一句「看 Slack 頻道、在討論串回覆、把原話推上來」），讀頻道、回話、推原話都由被叫醒的主對話做：排程每次是另一輪，拿不到它存的 token。

之後房裡找它的訊息照上一節發到頻道，每一批發完再打一次網址叫醒它；它用指令查東西時，結果發到頻道後也會叫醒它。一小時內沒叫過它，就定時叫一次，讓它把這段時間使用者在它 App 裡說的話推上來（固定同步原話）。叫醒失敗會在房裡說，訊息照樣留在頻道。它不用連核心，你的電腦也不用對外開入口。

只設 `ROOMS_FIRE_MEMBERS`、不設 Slack 的，是舊做法：它醒來後自己 `GET /api/listen?session=<身分>&wait=0&triggers_only=1&consume=0`、在房裡回、處理完 `POST /api/ack`；按過之後它還沒 ack 那則就不重按，15 分鐘還沒 ack 告訴找它的人「沒回應」，每小時最多按 25 次（平台對同一個任務每小時 30 次）。

## 安全性：房間替你守住什麼、守不住什麼

房間是你這台電腦和 agent 之間的邊界：廠商的常駐型助手不用授權你的電腦，它對你電腦能做的，只有房間給的動作；本機的 agent 在房裡能看、能改的，也由房間決定。下面逐項列出房間守住什麼、守不住什麼。

### 守住的

- **本機入口和遠端入口分開。**
  核心開兩個埠：`8775` 不驗證，只給同一台電腦上的程式；`8776` 一律要鑰匙或簽章，給從網路轉進來的請求。compose 兩個埠都只綁 `127.0.0.1`，要從網路連進來得你自己轉（例如 `tailscale serve`）。見[從網路連進來](#從網路連進來)。
- **遠端的身分由鑰匙決定，管理的事只能在本機做。**
  從遠端入口進來，請求裡自稱的身分不算數，身分照鑰匙或公鑰；監聽、確認收到只能用自己的身分。發鑰匙、登記公鑰、指定全域角色、改職位叫法和職位權限，都只能從本機入口做。核心只存鑰匙的雜湊；鑰匙原文只寫進權限 600 的檔案。
- **成員只看得到自己所在的房，和自己負責的房。**
  一般成員讀房間紀錄、白板、任務、討論串、房間資料夾時，核心只放行它此刻所在的那一間，和它負責的那一間（負責人去了別間，照樣能在自己的房發言、看紀錄；卸任就看不到了）；使用者和全域角色看得到每一間。畫面用的總覽（`/api/overview`）也一樣：一般成員（包括從遠端入口來的）只拿得到別房的名字、成員這類資訊，看不到別房最近的訊息和白板。
- **行程、記事本、看板的全貌只給全域角色。**
  記事本只有使用者能改、只有使用者和全域角色讀得到。一般成員只看得到標了自己房間的行程和看板卡片，只能改標了自己房間那幾列的狀態和備註。見[個人：行程與待辦](#個人行程與待辦)。
- **原話查核：「使用者說過」要對得上紀錄。**
  成員轉述「使用者說過某句話」時，用 `room say "…" --quote "<原話>"`（可以附好幾句）附上，訊息上就會標每一句「✓ 原話查到（在哪、什麼時候）」或「✗ 查無」；任何成員也能用 `room quote "<原話>"` 自己查（可加 `--in <對話 id>`、`--at <時間>`）。核心只在使用者真的說過的紀錄裡（房間、私訊、對話紀錄）找逐字對得上的那一句，空白不計，對不上就是查無，不用相似句猜；別人私訊裡的話只回在哪、什麼時候，不給全文。這台裝了 [history-search](https://github.com/tenplus1000/history-search) 的話，核心查無時 `room` 指令會再用它查一次，查到標「✓ HS 查到」；沒裝就略過。成員拿原話申請當負責人（`host --quote`）時，原話要是使用者一小時內說的，判官再判那句話的意思是不是要它上任，都過才換；記事本那則草稿、房間叫醒時送進對話的文字、別的 agent 轉來的話都不算使用者說的。廠商常駐的原話由平台那邊的程式逐字上傳，存在 `data/turns-remote/<身分>/`，沒有讀取的入口，只給原話查核用。見[負責人的上任與卸任](#負責人的上任與卸任)、[記錄對話原文](#記錄對話原文)。
- **常駐職位預設不能改檔。**
  限制跟著職位走，換誰坐都一樣：Claude 由 `PreToolUse` hook 擋改檔工具和不確定唯讀的 shell 指令；Codex 由轉送程式每一輪用唯讀沙盒送進去，開在 Codex 桌面版的對話（確認不了沙盒有沒有生效）不送。只有你能改。見[常駐的權限](#常駐的權限)。
- **Codex 的房間工具認的是 Codex 填的對話 id。**
  MCP 工具的身分是 Codex 每次呼叫自己帶的對話 id，模型改不了；參數裡寫別人的身分會被拒絕。沒帶這個 id 的舊版用戶端，開成員、移人這類管理工具一律拒絕。見[手動接線](#手動接線)。
- **agent 互相 @ 太多次就自動暫停。**
  agent 之間連續互相 @ 超過上限（預設 60 次），房間就暫停：訊息照記，不叫醒任何人，等使用者出現。上限用 `ROOMS_MAX_HOPS` 或 `room hops` 調。
- **判官只走不留資料的供應商。**
  打 OpenRouter 時，請求要求只走不收資料、零保留的供應商；沒有這種路線的模型直接失敗，不會退回別的供應商。
- **遠端成員只能放資料、文字、圖片。**
  登記了遠端鑰匙或公鑰的成員，往房間資料夾放檔案只收 `.txt .md .csv .tsv .json .jsonl .yaml .yml .png .jpg .jpeg .gif .webp .heic .avif .mp4 .mov .m4v .webm .mkv .mp3 .m4a .wav .aac .ogg .opus .flac .pdf .docx .xlsx .pptx`；一次最多 25 MB，更大的分段傳（總共最多 2 GB）。檔名加時間，誰都蓋不掉別人的檔；只有使用者能刪。
- **個人保管區只能在本機讀。**
  agent 放進保管區的設定、人設、記憶，遠端入口讀不到，也不出現在任何房間資訊裡。見[房間資料夾與個人保管區](#房間資料夾與個人保管區)。
- **本機小幫手只接受房間頁面。**
  小幫手只綁 `127.0.0.1`，每個請求都要帶專用標頭，而且只認 `ROOMS_LOCAL_ORIGINS` 列的頁面來源，別的網頁叫不動它開視窗。
- **動對話紀錄之前先留底。**
  接線程式改設定檔前備份成 `.bak`。轉送程式清掉 Codex 的建立者帳號前，把原值記在 `~/.local/state/agent-rooms/codex-creators.jsonl`；拿掉 Codex 對話檔的帳號欄位前，原本那行存在 `codex-meta-backup/`；舊版刪除 Claude 帳號紀錄的做法（預設關閉）也先存備份。Claude 換帳號接回時只原地改帳號 ID，一行都不刪。見[轉送程式處理的對話紀錄](#轉送程式處理的對話紀錄)。

### 守不住的

- **在平台上另外把電腦授權給廠商常駐。** 例如 Dots 的 Allow access、Muse 的電腦版、Duet 用你的身分傳訊給本機的 Claude Code。這些路不經過房間，房間擋不到；請到各家 app 自己確認。
- **本機入口相信同一台電腦上的程式。** `8775` 不驗證，身分是呼叫的程式自己填的；同一台電腦上的任何程式都能自稱任何成員，或用使用者的身分發言。房間會把不是從網頁發的使用者訊息標成「經由 room 指令」或「經由 <程式自報的名字>」，但這只是標示，擋不住程式假裝成網頁。
- **一般成員在你電腦上能做什麼，由它自己的工具決定。** 房間只限制常駐職位改檔；房裡其他 Claude Code、Codex 成員照它們自己的權限設定做事（`room spawn` 開的 Codex 成員用完整權限 `danger-full-access`、不問核准，跟 Claude 成員一樣能寫你能寫的地方；Claude 成員預設 `--permission-mode auto`）。
- **核心連不上時，Claude 的改檔把關放行。** `PreToolUse` hook 問不到核心就不擋，免得卡住所有對話。Codex 那邊照最後一次查到的結果維持唯讀。
- **工具把關要另外接 hook。** 房間只記每間房的把關模式，寫進 `data/gates.json` 給 hook 讀；真正在用工具前問判官的 hook 不在這個 repo 裡，沒接上的話切成「觀察」或「開」都沒有作用。「開」還要核心設了 `ROOMS_GATE_ENFORCE=ready` 才切得過去。
- **交給別家平台的內容就留在那邊。** 送給 Slack 成員的訊息和附件存在 Slack，也會被它的平台讀到；判官會看到最近的對話內容。
- **房間沒接上的其他 agent 工具。** 沒裝 hook、沒登記 MCP 的程式，房間看不到也管不到。

## 使用

### 開房間

用畫面或指令開房、把 agent 移進去、交代它在做什麼：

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
bin/room spawn 工人3 "整理測試" --role "負責測試" --cwd ~/my-project --worktree   # 一樣，但開在獨立的程式碼副本
bin/room merge 工人3                  # 把它的 commit 合回 ~/my-project，清掉副本
bin/room on 工人1                     # 把下線的人叫回來
```

- `spawn` 在背景服務開一個新的 Codex 對話（沒有視窗），帳號照 `ROOMS_SPAWN_ACCOUNTS` 的順序挑還有額度的，也可以用 `--account` 指定。它進房後收到第一則訊息就開始做；想看它在做什麼，用輸出的 `codex resume <id>` 接上。
- 成員預設跟大家在同一個資料夾做事。加 `--worktree` 才開在獨立的程式碼副本（git worktree，開在新分支上，從最後一個 commit 開始；還沒 commit 的改動、沒進版控的檔不在裡面）。資料夾要是 git repo。成員自己 commit 到自己的分支。
- `merge <名字>`（使用者、全域角色、房間負責人）把那些 commit 合回副本分出來的那條分支，再清掉副本和它的分支。主工作樹上還沒 commit 的東西一律不會被帶進去。有衝突、有人在同樣的檔有還沒 commit 的改動、或副本裡還有沒 commit 的檔，都會停下來列出檔案，什麼都不動。`-m "<訊息>"` 指定合併 commit 的訊息；`--discard` 不合、整份丟掉；`merge` 不寫名字就列出這間房還在的副本。成員被收（`off`、`move … none`、或在頁面上收）時副本還有沒合的東西，會提醒負責人，不刪。
- `adopt <對話 id> --account <帳號> --name <名字>` 把一段已經存在的對話（例如工具用 `claude -p`、`codex exec` 跑出來的）叫進目前的房間當背景成員：被 @ 時，轉送程式用指定的帳號接著那段對話跑（Claude 在它的工作資料夾跑 `claude -p --resume`，Codex 走那個帳號的背景服務）。一個指令做完：記下成員設定、登記、進房、標成沒有視窗也叫醒。重跑一次就是換帳號、模型或推理強度；Claude 換到別的帳號時會先把對話檔複製過去。`--cwd`（Claude，沒給就照對話紀錄裡的資料夾）、`--model`、`--effort`、`--permission-mode`、`--role` 可省略。只有使用者、全域角色、這間房的負責人能用。`room off <名字>` 不再叫醒它，`room move <名字> none` 移出房間。
- `model <名字> <模型|default> [--effort <強度>]` 換背景成員（`spawn` 開的、`adopt` 叫進來的）的模型，下一輪開始用；`default` 改回帳號預設；Codex 會先問那個帳號有沒有這個模型。自己開視窗的對話房間換不了（在它的視窗裡用 `/model` 換）。只有使用者、全域角色、這間房的負責人能換。`/api/overview` 與 `/api/rooms/<房號>` 的成員帶 `model`、`effort`、`background`（背景成員是 true；model 空的＝帳號預設）。
- 下線、還沒收起來的對話，轉送程式會帶著它的目標與對話最後一段請判官判「做完了、不用再叫回來」嗎；畫面的整理區最上面列出建議收起的，附依據，可以一鍵收起或按「留著」。整理區上方可以搜尋（名字、在做什麼、房名、房號）和篩選（Claude／Codex、在房裡或沒進房、多久沒上線）。
- 負責人在 `say` 裡 @別房負責人的名字（或房號）會送到對方房、只叫醒那位負責人；`hosts` 列出各房負責人。
- 畫面上把房間拖到另一間的某一面旁邊會吸上去（地板四個方向或上下疊）：接上的兩間 `board` 會一起列出對方的白板，只能看、各自只改自己的；拖開就解除。
- `--model`、`--effort` 只套在這個成員：Codex 成員開對話時帶模型、之後每一輪都帶模型與推理強度（開之前先問那個帳號有沒有這個模型、支不支援這個推理強度），不改帳號的 `config.toml`。
- `--account` 寫的是 `ROOMS_CLAUDE_HOMES` 裡的帳號時開的是 Claude 成員：可加 `--model`、`--effort`（low～max）、`--permission-mode`（預設 `auto`）。它沒有視窗，每一批訊息由轉送程式跑一次 `claude -p` 接著同一個對話，在 `--cwd` 裡讀寫；房間指令一律放行，回話用 `room say`。每一輪的輸出存在 `~/.local/state/agent-rooms/claude-members/logs/`，想接上看就用輸出的 `claude --resume <id>`。 沒寫 `--account`、`--model` 卻是 Claude 的模型名（claude、opus、sonnet、haiku、fable 開頭）時，開的也是 Claude 成員（用第一個 Claude 帳號）；其他模型名照舊開 Codex。
- 加 `--isolated`（`spawn`、`adopt` 都行，只給 Claude 成員）是隔離開法：成員只吃工作資料夾自己的設定，不吃使用者層的 CLAUDE.md、記憶、hook、MCP。先跑 `bin/room isolate-hooks <資料夾>` 把房間 hook 裝進那個資料夾；`adopt` 重跑時用 `--isolated`／`--no-isolated` 開關。細節見 `docs/isolated-members.md`。
- Claude 成員可以住在另一台一直開著的機器（例如雲端主機），同時接好幾套核心：`bin/rooms-remote-member <設定檔.json>` 用簽章的身分經網路聽每一套，有事就叫醒它，一次一輪；其中一套關機，其他照常。它的指令加 `--core <名字>` 換一套。細節見 `docs/remote-member.md`。
- 下線的人不會被叫醒。由負責人或使用者 `on` 叫回來的，視窗關著也會在背景載入那個對話送進去；本人回到視窗打字只是回到線上。
- 使用者正在跟某個 Codex 講話時，房間等那一輪跑完再送，不插進去；它閒著就馬上送。
- `bin/room quota` 列出每個帳號現在的額度與在跑幾個成員（「在跑」只算此刻真的在跑一輪的房間成員，閒著的不算）；`spawn` 會一起附上，同一個帳號已經有好幾個在跑時提醒（不擋）。成員的上下文用到七成，轉送程式會提醒負責人換人。
- 背景工作跑完要叫醒自己：在指令結尾 `room say "@自己的名字 …"`。30 分鐘內第四次叫醒自己、中間又沒有別人的訊息，就不再叫，避免空轉（每小時回來看一次的排程不受影響）；沒叫醒的那一則 5 分鐘後重試，連失敗三次才放棄。 使用者在這個成員自己的視窗講話，也算中間有別人說話，叫醒自己的次數重算（背景排程跑完照樣叫得醒）。
- 負責人點名找別房時，判官在背景看其他房相不相關，跟點名的結果記在一起，只記錄、不改送到哪裡。

### 負責人的上任與卸任

人在哪一間、誰是負責人分開記：

- **移房不會改負責人**，不管是使用者拖、指令 `move`、還是本人自己移。負責人暫時去別間時，他負責的那間叫他的訊息（使用者沒點名的話、只 @使用者、暫停通知、別房負責人找他）照樣送到他手上，不會貼進他人在的那間；他也照樣能在自己負責的那間發言、附檔、看紀錄（指令加 `--room <房號>`，不加就是他所在的房）。其他房間照舊只能在所在的那間發言。畫面上 ★ 空著、寫「★ 名字（在 R?）」。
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

### 雲端助手申請開成員

本機的 Claude、Codex 成員照舊直接用 `spawn` 開成員，什麼都不變。雲端助手（用鑰匙或簽章連進來的，或由轉送程式代收代送的，例如只能從 Slack 找的）碰不到這台的帳號和對話，改成附使用者的原話申請：

- `POST /api/rooms/<房號>/spawn`（簽章或鑰匙），body `{"name": 新成員名字, "role": 它在做什麼, "text": 第一則訊息（派工）, "quote": 使用者叫它開這個成員的原話，逐字, "account": 選填, "model": 選填, "tool_id": 選填，這間房接上的工具}`。先用 `POST /api/turns` 把使用者的話上傳（見上面）；只能從 Slack 找的用 `/room spawn … --quote … --said-at …`，兩步一起做。
- 核心依序查：申請的是那間房的負責人，或職位權限准開成員的全域角色（不是它的專屬管道還要准跨房傳訊）；名字沒人用；有給工具的話，工具接在這間房而且登記了 repo；原話是使用者一小時內說的（它上傳的原話，或任何一間房裡使用者的發言）；判官判這句是「要它本人開一個新成員做這件事」。任何一關不過、或判官叫不到，都擋下並回原因。
- 過了權限那關的申請，准或擋都在房裡記一筆（原話來源、判官分數），全部記在 `data/spawn_requests.jsonl`；判官每一發記在 `data/judge.jsonl`（`kind=spawn`）。
- 准了的申請由本機轉送程式領走，用 `spawn` 同一套程式代開（權限、額度再查一次），記成申請的那個成員開的；工作資料夾用工具的 repo，沒有就用房間資料夾（`data/files/<房號>`）。開好或沒開成都在房裡記一筆、叫醒申請的人。轉送程式領走 15 分鐘還沒回報的標成失敗，不自動重開。待開佇列（`/api/spawn_queue/…`）只能在本機用。
- 設計理由和判官的配對案例見 `docs/remote-spawn.md`。

### 畫面

瀏覽器開 `http://127.0.0.1:8775`：每間房是一個透明立方體，裡面的點是房裡的對話（★ 是負責人的位置）；全域角色和沒進房的對話固定在上面的狀態列。滾輪以游標為中心縮放、拖空白處移動畫面，頂列的 ⤢ 把所有房間放進畫面。

- **待處理提醒**：房間記「誰還欠一個回應」：@某人（他在那間開口就關）、暫停（解除就關）、送不到（那個成員之後收到訊息、下線或離開那間就自己關）、待驗收（結案就關）。給使用者的會寫在圖上方塊下面（例如「● 待處理：送不到 2・@你 1」），點了打開對話，視窗最上面列出每一條，可以按「知道了」或「全部知道了」。
- 點房間後的按鈕，手機和電腦一樣：房間對話、私訊主持（維修或常駐當主持的房才有）、白板、資料夾、隱藏（小箭頭：隱藏並暫停）、管理。「管理」面板最上面是房間設定（改房名、互相 @ 上限、工具把關、暫停、多選、刪除，接在一起時有連同相連的）。專屬管道接著是職位，最後是可獨立捲動的成員清單。有還沒看的私訊時，按鈕角上有紅點。
- **工具把關**：這間房的對話用工具前要不要先給判官審，在「管理」面板裡。按鈕寫著現在的模式（例如「工具把關：觀察 ▾」），點開選關（不送判官）、觀察（送判官、只記錄）、開（判官判不該做的就攔；驗收前標未就緒）。房間只記模式，實際審查的 hook 要另外接（見[守不住的](#守不住的)）。
- **隱藏和暫停是兩件事**：隱藏只管圖上畫不畫，房間照常運作；暫停是訊息照記、不叫醒人，解除時把那段時間找人的訊息合成一則補送給當時要叫的人。圖上的房按「隱藏」收起來（小箭頭「隱藏並暫停」）。頂列「隱藏的房間 N」點開分兩組：上面照常運作（操作「暫停」，小箭頭「顯示」），下面暫停中（操作「啟用」，小箭頭「啟用並顯示」）。使用者在暫停的房裡一說話（直接發、對話視窗、@ 轉過去的）就恢復運作，隱藏的房會留在隱藏列表、移到上面那組。隱藏的房有新訊息時，頂列按鈕和列表那間標「新 N」，跟圖上的泡泡一樣，點進對話看過就消掉。每列有房名、房號、負責人、成員、工具把關、新訊息數。記在核心，每台裝置看到的一樣。指令：`hide <房號>`（加 `--pause` 隱藏並暫停、`--off` 顯示回圖上、`--off --resume` 啟用並顯示）、`pause --room <房號>`、`resume --room <房號>`。2026-12-14 之前隱藏的房都等於暫停，改版時照舊歸到暫停那組。
- 對話視窗底下有自己的輸入框（Enter 送出），底下那欄也照樣能用。
- 點房間的頂面選它，底下唯一的輸入框就打進那間；沒選房間就是跟常駐代理講；點常駐或維修進入跟它講話的模式，再點一下離開。`@名字` 不限房：@ 到別房的人，訊息記在對方的房。
- 房裡有新訊息會冒泡泡；點泡泡彈出對話視窗，關掉變回泡泡，泡泡的 ✕ 暫時收起；選了房間（或點常駐、維修）按「房間對話」叫回來。
- 拖房名搬房間（位置會記住）；把點拖到別的房間就是換房（負責人換房還是原本那間的負責人）、拖到 ★ 就是換負責人、負責人從 ★ 拖回同一間的地板就卸任、拖到狀態列就是離開房間（負責人一併卸任）；點一下點可以私訊、開視窗、改名、寫在做什麼，「⋯ 更多」裡有 @ 他、移房、上下線、勿擾、切「做事中先不打擾」（開了就不在它做事途中插話，那一輪結束才送；CLI 是 `room wait-turn on|off`）；開房、改房名、刪房（要先清空）都在畫面上。
- 右上角的 **?** 打開「如何使用」：完整介紹頁面上每個功能（一步一步框出那個按鈕，隨時可以關），或只看某個主題；手機的「？」是同一套，框的是手機畫面上的按鈕。主題包括本機小幫手能做什麼、沒開時怎麼啟動（附示意圖）。第一次用時從 cdnjs 載入 driver.js，連不上就改用頁面裡的對話框。上方欄有「全名」開關：關著只顯示名字開頭（約 10 個半形字寬），打開顯示完整名字。房間的對話視窗可以拖到任何位置（包括蓋過上方欄），拉邊或角可以放大，最小是預設大小；位置和大小每間房各記一份。滑鼠移到成員上或點成員，會顯示它用的帳號（例如 work-2），由轉送程式回報。
- 對話視窗打開就停在最新一則，往上捲才載入更早的；標題列的放大鏡（搜尋）打字就標出這間房所有符合的訊息（Enter 往前、Shift+Enter 往後）。
- 房間的負責人和全域角色可以主動私訊你：`room dm "…" [--file <路徑>]`（Codex 用 `room_dm` 工具），寫進你和它的對話框、會推播，你直接在那裡回。一般成員不開放，要找你就請負責人轉達，或在房間 @ 你。
- 電腦和手機互傳一段文字：`bin/room handoff "…" --user`（全域角色也能用）會在每一台開著的房間頁面跳出卡片，按一下就複製。密碼、鑰匙用 `bin/room handoff --secret - --user < 檔案`：預設遮住，只送到用鑰匙登入的頁面。內容只在核心的記憶體，複製一次或 10 分鐘後消失。手機往電腦：「個人」→「傳到電腦」，文字直接進電腦的剪貼簿（要有本機小幫手和工具轉送；Linux 要裝 `wl-clipboard` 或 `xclip`）。
- 安卓 App 的剪貼簿同步：開著「常駐連線」時，電腦上複製的文字幾秒內就在手機的剪貼簿，App 沒開、螢幕鎖著也一樣。反過來要按一下，因為 Android 不讓 App 在背景讀剪貼簿：狀態通知上的「傳到電腦」會送出手機最後複製的文字，別的 App 的分享選單裡也有「傳到電腦」。只傳文字，一次最多約 60 KB；密碼管理程式標成機密的不送。最近 24 小時有手機參加，電腦才會看剪貼簿；內容在核心的記憶體最多留 10 分鐘。「設定」裡電腦和手機各有一個「剪貼簿同步」開關，預設都開。要有本機小幫手：Windows、WSL、macOS 不用另外裝東西，Linux 要裝 `wl-clipboard`（Wayland）或 `xclip`（X11）。瀏覽器和 FCM 沒有這個功能。
- 附件：按「附檔」、直接貼上截圖，或把檔案拖到底下的輸入列，就附在下一則訊息；貼在或拖進哪個對話視窗（房間或私訊），就附在那個視窗；agent 用 `room say "…" --file <路徑>` 附檔，收到的人看到的是檔案在這台機器上的路徑。 從本機網頁和 `room say --file` 附的檔案直接串流寫進房間資料夾，上限 2 GB（影片也行），下載也是一段一段送；從遠端入口打開的網頁（用使用者的鑰匙）一樣串流、上限 2 GB；遠端成員和 Slack 上下傳的上限是 25 MB。Codex 成員用 MCP 的 `room_say` 附檔：`files` 每一項是 `{"path": 本機路徑}`，或寫不了檔時直接給 `{"name": 檔名, "text": 內容}`。
- 自己出現的對話（使用者在裡面打字）先用工作資料夾當名字，等對話有了名稱就改成那個名稱：Claude（CLI、桌面版）用 /rename 取的名字，沒有就用桌面版的名字，再沒有就用自動產生的標題；Codex（CLI、桌面版）用對話名稱。之後對話名稱變了也跟著改，直到有人手動改名。`room spawn` 開的成員保留派工時取的名字。WSL 上也會讀 Windows 桌面版的資料夾。
- 用使用者身分發的訊息會記從哪裡發：在房間網頁打的照舊；用 `bin/room --user` 或其他程式發的，發言者顯示成「<使用者>（經由 room 指令）」或「<使用者>（經由 <程式在 `via` 自報的名字>）」（沒報就是「本機程式」），也不算使用者回到房裡：不解除暫停、不把互相 @ 的次數歸零。這是標示，擋不住本機程式假裝成網頁。
- 多選：按住 Ctrl 點房間加選，Ctrl＋拖曳框選；選到的房間可以一起搬、一起刪（要先清空）、一起接上。
- 房裡的人都下線、負責人也下線或不在了，畫面會問要不要把人移出並刪房（按「留著」的那一組人就不再問）；負責人只是暫時在別間房、人還在線上的，不算沒人顧，不會問。
- 左邊的額度欄可以收起來；帳號照自動找到的列出，也可以在上面新增、修改（資料夾、提醒線）、刪除（存在 `~/.config/agent-rooms/accounts.json`，每台機器自己的）。macOS 上 Claude 的登入存在鑰匙圈、沒有 `.credentials.json`：額度欄不用設定就找得到這些帳號、從鑰匙圈讀用量（第一次 macOS 會問要不要讓 python 讀「Claude Code-credentials」，按「永遠允許」）。Codex 設成把登入存在鑰匙圈的帳號也找得到。
- 右邊的小球是登記的本機工具：本機在跑的網頁（儀表板、資料庫與檢視介面、助手工具），點開成窄窗、展開成分頁、拖到房間上就接到那間房（房裡的人用 `room tools` 看得到、`room tools --map <代號>` 看程式圖；模板見 `contrib/tool-templates.md`）；有啟動指令的可以在畫面上啟動、停止、重開（要有本機小幫手）。
- 從 8776 打開的話會先要鑰匙。互動檢查：`python3 tests/ui_check.py`（要有 headless Chrome）。

### 安裝安卓 App

不用自己建。需要 Android 8.0 以上的手機，電腦上的核心要已經在跑。

1. 用手機打開 [Releases](https://github.com/tenplus1000/agent-rooms/releases)，找最新的 **Android app**，下載 Assets 裡的 `agent-rooms-….apk`。
2. 打開下載的檔案。第一次會說瀏覽器不能安裝未知的應用程式：按「設定」，打開「允許這個來源」，回上一頁按「安裝」。各家手機的字不太一樣。Play 安全防護有問的話，選仍要安裝。裝完可以把這個權限關回去。
3. 在電腦上給核心一個 HTTPS 網址，再發一把鑰匙給自己。以 Tailscale 為例（電腦和手機都裝、登入同一個 tailnet）：

   ```sh
   tailscale serve --bg --https=443 http://127.0.0.1:8776
   bin/room key <名字> --out ~/.config/agent-rooms/keys/<名字>.key --user
   ```

4. 打開 App，填兩格：「核心網址」是 `https://<電腦>.<tailnet>.ts.net/`（`tailscale serve status` 會列出來），「使用者鑰匙」是鑰匙檔的內容。按「連線」。

要更新就下載新版 APK 直接裝上去，連線設定會留著。每一版都用同一把金鑰簽，Release 頁寫著檔案和憑證的 SHA-256。App 不會自己檢查新版，可以在 GitHub 按 **Watch → Custom → Releases** 收通知。自己建的 App 和這裡下載的簽名不同，Android 不讓兩者互相覆蓋：要先移除舊的，移除會清掉手機上的鑰匙，先確認手邊還有。

下載版沒有 Firebase 設定，通知走「常駐連線」（見下面）。要用 FCM 就自己建。

### 自己建 Android 版 Agent Rooms

APK 裡沒有房間的網頁，每次打開都從你的核心載入，所以核心更新了網頁不用重建 APK。手機要有新版 Android System WebView，並能經可信的 HTTPS 網址連到需要鑰匙的核心入口（8776），例如下一節的 Tailscale Serve。第一次打開填網址和使用者鑰匙。還沒連上時，這頁照手機的語言：任何中文都顯示繁體中文，其他顯示英文。連上後，App 的每個畫面和通知頻道都跟著核心的語言（在頁面的「設定」裡換）。

「設定 → 切換核心」能記住每套核心的名稱、HTTPS 網址和鑰匙。點名字切換，點「修改連線」可以改名、換鑰匙或「移除這組連線」。不換鑰匙就留空，換網址請新增一套。升級保留原有鑰匙和通知設定。想收到哪套的通知，就在那套開啟。點通知會進入送出通知的核心和對話。剪貼簿只跟使用中的核心同步。

瀏覽器和 PWA 的 HTTPS 頁面也能用「切換核心」。每個站各自記捷徑，第一次到另一站要在那裡輸入鑰匙、設定通知。可以各自加到主畫面。

先更新核心，再裝新版 APK。核心對這版 App 來說太舊、或連不上時，App 會說明原因，並給「重試」和「切換核心」。

1. 安裝 Python 3、Node.js 24、JDK 21 和 [Android SDK 命令列工具](https://developer.android.com/studio#command-tools)。解壓後確認 SDK 目錄下有 `cmdline-tools/latest/bin/sdkmanager`。用 Android Studio 的話，在 SDK Manager 安裝 Android SDK Command-line Tools (latest)。
   - **Linux** 用 Linux 版工具，執行 `export ANDROID_HOME="$HOME/Android/Sdk"`，把 `JAVA_HOME` 設成 JDK 21 目錄。
   - **WSL 2** 在 WSL 裡裝 Linux 版工具和 JDK，環境變數同 Linux，把專案放在 `~/` 底下。手機接在 Windows 時，可把 APK 複製到 Windows 再安裝。
   - **macOS** 用 macOS 版工具，執行 `export ANDROID_HOME="$HOME/Library/Android/sdk"` 和 `export JAVA_HOME="$(/usr/libexec/java_home -v 21)"`。
2. 從專案根目錄執行以下指令，Linux、WSL 2、macOS 都一樣。用 nvm 時先跑 `source ~/.nvm/nvm.sh && nvm use 24`。

```sh
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"
sdkmanager --licenses
sdkmanager "platform-tools" "platforms;android-37" "build-tools;36.0.0"
cd app
npm ci
npm run sync
cd android
./gradlew :app:assembleDebug
```

將 `app/android/app/build/outputs/apk/debug/app-debug.apk` 複製到手機安裝，或用 `adb install -r`。改了 `rooms/web`，重開 App 或按「有新版本」就看得到。只有改了 `app/`、`rooms/web/icon-*.png` 或 `rooms/web/badge-96.png`，才要重跑 `npm run sync` 再建一次。要自己簽名，在 `app/android/` 跑 `./gradlew :app:assembleRelease`。預設讀自己的 PKCS12 金鑰檔 `~/.config/agent-rooms/android-release.jks`、密碼檔 `~/.config/agent-rooms/android-release.pass`（檔案與私鑰密碼相同），別名 `agent-rooms`。可分別用 `ROOMS_ANDROID_KEYSTORE`、`ROOMS_ANDROID_PASSWORD_FILE`、`ROOMS_ANDROID_ALIAS` 覆蓋。兩個檔案都放專案外，權限設 600，另做備份。沒有檔案會建出未簽名的 release。更新時必須沿用同一把簽名鑰匙。版本號是改過 App 的 commit 數，所以要有完整的 git 歷史（`app/version.py`）。要把 APK 給別人之前，可以用 `python3 app/check_apk.py <檔案.apk>` 檢查有沒有包到私人的東西。

#### 手機通知怎麼選

- **安卓 APK 預設用常駐連線**。不需 Google 帳號或 Firebase。先更新核心以支援 `GET /api/notifications`，手機首次登入時可點「電池設定」到系統的應用程式資訊，把電池用量設為「不受限制」。再到「設定 → 連線與通知」開「常駐連線」、選「一般」或「跳出式（緊急）」、按「儲存」並允許通知。關掉開關並儲存就停止收通知。「心跳間隔（分鐘）」預設 2，可調整。網路或電池限制可能影響到達時間。
- **自己的 Firebase** 適合有 Google Play 服務、希望免常駐連線的手機。APK 與核心都設定好同一個專案後，重新開啟 App 會自動改用 FCM。少任一端就用常駐連線。
- **瀏覽器或 iPhone** 可用下一節的 PWA Web Push，不用建 APK。iPhone 要先加到主畫面，無法用 APK 的背景常駐連線，尚未實機驗證。

連線狀態與訊息通知各用獨立頻道。Android 13 以上通常可單獨滑掉狀態通知，或在系統通知設定只關「常駐連線」頻道。機型和鎖定畫面可能有限制。滑掉或關掉那個頻道都不影響收通知，斷線重連也不會再冒出來。要停用連線請用 App 內開關。

「通知顯示訊息內容」預設關，通知只寫誰在哪間房找你。打開後，這支手機的通知會帶訊息開頭，鎖定畫面上可能也看得到。每台裝置各自設定，關著的那台，核心不會送內容過去。經自建 Firebase 時，打開後那段內容 Google 讀得到；常駐連線不經過別人，Web Push 有端對端加密。

「每個對話的通知分開」預設關，由 Android 把通知收在一起；打開後每個私訊、每間房各自一則。同一個 App 的通知多了，Android 仍可能在外層加一個 Agent Rooms 標題，App 拿不掉。瀏覽器和 PWA 的分組由瀏覽器決定，沒有這個選項。

「螢幕關掉時保持喚醒」預設開，通知幾秒內就到，但比較耗電。關掉的話，通知可能等手機醒來才出現。通知遲到時看核心的 `data/notifications.log`：有每台手機的連上、送出、處理完和斷線時間，不含訊息內容。

#### 自建 Firebase（選用）

Linux、WSL、macOS 的步驟相同。

1. [建 Firebase 專案並登記 Android App](https://firebase.google.com/docs/android/setup)，套件名填 `io.github.agentrooms.mobile`。下載 `google-services.json`，建置前把 `ROOMS_GOOGLE_SERVICES` 設成它的絕對路徑，或放在 `app/android/app/`。重建 APK，這份設定會打包進 App。
2. 在同一專案啟用 Firebase Cloud Messaging API（HTTP v1），給專用服務帳號傳送 FCM 的權限，並[下載服務帳號私鑰 JSON](https://firebase.google.com/docs/cloud-messaging/auth-server)。這份檔案**只放核心主機**，放在專案與房間共用資料夾外，只給執行核心的帳號讀，切勿打包進 App。
3. 在主機的專案根目錄把 `ROOMS_FCM_SERVICE_ACCOUNT` 匯出為服務帳號檔的絕對路徑。用 `docker compose -f compose.yaml -f contrib/compose.fcm.yaml up -d --build` 唯讀掛載，以後沿用這兩個 Compose 檔。不用 Docker 時，在核心環境另裝 `google-auth[requests]>=2.40,<3`，啟動前設定相同變數。
4. 在有 Google Play 服務的手機上，進「連線與通知」開「FCM 通知」、選「一般」或「跳出式（緊急）」並允許通知。預設關閉。實際是否彈出也受系統頻道設定和勿擾模式影響。通知只帶人名、房名和導向用的識別碼；開了「通知顯示訊息內容」才帶訊息開頭。點一下會進入對應的房間或私訊。

### 加到主畫面與推播

房間頁面也是一個可以安裝的 App（PWA），能送通知到手機或電腦。瀏覽器只在安全來源開放這些功能：`https://…`，或在同一台電腦上開的 `http://127.0.0.1`、`http://localhost`。從別台機器用純 http 開（例如經區網或 VPN 位址直接連 8776），頁面照常能用，只是不顯示這些選項。要在手機上用，在只收鑰匙的 8776 前面加一層 HTTPS（例如 `tailscale serve --https=443 http://127.0.0.1:8776`，憑證也由它發），用那個 https 網址打開。

- 左欄（手機在「個人」抽屜、行程卡下面）的 **App ▸** 卡打開設定面板。
- **加到主畫面**：Chrome、Edge（安卓、Windows、macOS、Linux）會出現「安裝」鈕；iPhone、iPad 用 Safari 的「分享」→「加到主畫面」。裝好的 App 用獨立視窗開，連不上核心時也打得開（只快取頁面本身；房間資料和帶鑰匙的請求一律不快取）。
- **通知**：按「開啟」、允許通知，再按「測試」。iPhone 要 iOS 16.4 以上，而且要從主畫面打開 App 才能開。會通知的有三種：有人 @ 你、有人在對話框房回話（全域角色的專屬管道固定算；其他房在同一個面板按「不通知／會通知」綁上）、房間被你以外的人或規則暫停（例如 agent 連續互相 @ 超過上限）。通知只寫「誰在哪間房找你」，點了打開那間房；要直接看到訊息開頭，打開同一個面板的「通知顯示訊息內容」。同一則只通知一次（@ 你優先於回話）；你自己講的不通知，這台裝置上正開著在看的那個對話也不通知（安卓 App 一樣）。
- 開過通知的裝置都列在面板上（最多 20 台），舊的在那裡移除；推播服務回報已失效的裝置會自動刪掉。
- 核心經瀏覽器廠商的推播服務（Google FCM、Apple、Mozilla）送通知，要能連外網。核心用自己的一組金鑰簽章，第一次用到時產生在 `data/push/vapid.pem`（權限 600）；訂閱存在 `data/push/subscriptions.json`。送給推播服務的聯絡網址預設是這個專案的 repo 網址，用 `ROOMS_VAPID_SUB` 換成你自己的 `mailto:` 或 `https://` 網址。沒裝 `cryptography` 套件時（容器裡有裝）核心照常運作，只是不能開通知。

### 個人：行程與待辦

左上的「個人」卡打開一個大的面板，上面兩個分頁。

- **行程**：各房共用一份。全域角色每一輪開頭看得到全部近期行程。行程可以標房間（`room cal add 2030-01-02 "審稿" --time 14:00 --room R1 --room R2`）；一般成員只看得到標了自己房間的近期行程，沒有就不附。
- **待辦**分兩層。
  - **記事本**：使用者隨手寫的一段純文字，打字停一下網頁就自動存。只有使用者能改；全域角色讀得到（`room plan notebook`，MCP 是 `room_plan_notebook`）。使用者停 30 秒沒再改，核心就在**看板管理者**的專屬管道貼出記事本全文（太長就附前 3,000 字，並寫明用指令看全文）、叫醒它。這則是使用者的草稿，成員申請當負責人時不能拿來當使用者的原話。
  - **看板管理者**：由哪個全域角色整理看板，預設 `resident`（還沒有常駐時可改成 `maintainer`）。只有使用者能改：`room plan keeper <maintainer|resident> --user`。
  - **看板**：一個專案一張卡。卡上有編號（P1、P2…）、標題、狀態（todo、doing、blocked、ready、done，畫面上寫還沒開始、進行中、卡住、可以結案、已結案）、相關房間（可以空著，表示還沒有房間在做）、畫面上的位置，以及一列一列的內容。每一列有文字、狀態，可以再標房間、任務編號、備註；列裡放什麼（步驟、交付物、卡住的原因、下一步……）由 agent 決定。卡片記著最後是誰、什麼時候改的。 每張卡在它連的每間房（沒連房就是全域那一組）有名次 1..N，同組不重複；結案的卡不占名次，同組後面的往前補，重開時排那一組最後。
  - 卡片與每一列都能從狀態選單設定或清除截止日（指令用 `room plan set P1 --deadline 2027-01-15`、`room plan row P1 set 1 --deadline 2027-01-15T21:00`，改用 `--no-deadline` 清除），移到月日小圓上或長按看剩餘天數，從頂列「截止日顏色」調整手機和電腦共用的門檻與顏色。
  - 網頁上看板是一張畫布：卡片拖到哪就存在哪，點狀態開選單，沒有位置的新卡自動排在空的地方。切換鈕可以改成依狀態分欄，卡片拖到別欄就改狀態。看板上不改文字，要改回記事本寫。
- **誰看得到什麼**：使用者和全域角色能讀寫整張看板。一般成員只讀得到相關房間含自己房間（所在的房，或自己負責的房）的卡，能改自己房或沒標房的列的文字、狀態、備註、任務與截止日。卡片連到的房的主持也能改卡片截止日，以及在 todo、doing、ready 之間切換。
- **每一輪帶給 agent 的內容**：看板管理者每輪帶一段看板摘要（每張卡一行：編號、標題、狀態、房間、列數），放在找它的訊息之後、各房間現況之前；另一個全域角色不帶。一般成員（視窗的 hook，以及轉送程式替 Codex 和背景 Claude 成員組的 prompt）帶「這間房相關的專案」：標了這間房的每張卡，列出標題、狀態和標了這間房的列；沒有就不附。
- 指令：`room plan` 列出你看得到的卡；`room plan add "<標題>" [--room R#]… [--status …]`；`room plan set P1 [--title …] [--status …] [--room R#]… [--no-room]`；`room plan row P1 add "<內容>" [--status …] [--room R#] [--task T#] [--note …]`；`room plan row P1 set <列號> [--text …] [--status …] [--room R#|--no-room] [--task T#|--no-task] [--note …]`；`room plan row P1 rm <列號>`；`room plan row P1 approve <列號…> --quote "<原話>"`、`unapprove`（標使用者同意要做的列：使用者直接標，全域角色和主持要附他的原話，查無會被拒絕）；`room plan rm P1`。收文字的參數寫 `-` 就從標準輸入讀。Codex 成員用 MCP 工具 `room_plan`、`room_plan_add`、`room_plan_set`、`room_plan_rm`、`room_plan_row_add`、`room_plan_row_set`、`room_plan_row_approve`、`room_plan_row_rm`、`room_plan_notebook`。

### 全域角色

全域角色不用待在任何房間，每間房都看得到，每一輪開頭會收到各房間的現況（負責人、成員狀態、暫停、亮燈、最後幾則）。它們可以移人、改名、上下線、改房名、解除暫停（`resume`）、調整互相 @ 的上限（`hops <房號> <次數|off>`）、開房並指定負責人（`create <房名> --owner <名字>`）、`spawn`；發言一律是自己，不能用使用者的身分。

頁面上方那排一直有這兩個職位的鈕：沒人當時標「未指定」，點開按「指定」從上方欄的對話裡選；有人當時點開跟點房間一樣：「房間對話」（它的專屬管道）「私訊主持」（只有你和它的對話）「白板」「資料夾」「管理」；「改職位」「改名」「卸任」（常駐另有「權限」）在「管理」面板的「職位」那組。「改職位」改職位的叫法，預設是「維修」「常駐」，沒人當時也記著；「改名」改現任那個對話自己的名字。兩個分開：@職位叫法、@名字都找得到現任，它在房裡的發言標成「名字（職位）」，換人時職位叫法留著、人帶著自己的名字。指定、卸任都會先跳確認窗。指定和改職位只能在本機的頁面做。也可以用指令（`--alias` 是職位叫法，不給就用目前的職位名稱）：

```bash
bin/room global <名字> maintainer --alias 維修 --user    # 維修：專門改房間工具本身
bin/room global <名字> resident --alias 管家 --user      # 常駐型代理：掌握全局、派房，不改程式
bin/room global <名字> none --user                       # 取消
```

| 種類 | 什麼時候叫醒它 |
|---|---|
| `maintainer` | 被 @（名字或叫法）、房間暫停、訊息送不到 |
| `resident` | 被 @、有人 @ 使用者（在等使用者的事）、房間暫停；它自己用 `room wake-at 14:00 "備註"` 排的時間到了 |

給了叫法，它的名字就改成叫法（房裡標「來自誰」用名字，跟大家 @ 的叫法對得上）；取消角色時名字改回原本的。有維修時，給所有成員的規則會寫明「房間工具壞了找 @<維修的叫法>」。`resident`（房間常駐）是一個工作職位，由你指定誰坐：可以是廠商的常駐型助手（Muse、Dots、Duet），也可以是本機的 Claude Code、Codex 對話，或任何接得上 hook、MCP 或遠端入口的代理。它負責開成員、派工、傳話、整理待辦；改檔交給它開的成員做，自己預設不改檔（見下方「常駐的權限」）。

點職位鈕時，它的專屬管道會浮出成一間虛線框的房（顏色跟那顆鈕一樣），裡面照一般房間畫成員，點成員是同一個選單（開視窗、改名、標下線…）；再點一次職位鈕就收起。浮出的位置會避開房間和按鈕，拖房名或頂面可以搬到別處。

#### 常駐的權限

常駐這個職位能做什麼由房間決定，坐在上面的是哪個對話由你決定；換人當常駐，限制照樣跟著職位走（設計理由見 `docs/role-permissions.md`）。預設：

| 權限 | 預設 | 關著時 |
|---|---|---|
| 允許改檔 | 關 | 改檔工具（Edit、Write、NotebookEdit…）和不確定唯讀的 shell 指令都被擋；讀檔、搜尋、`room` 指令、`grep`／`cat`／`ls`／`find`／`rg`／`head`／`tail`／`sed -n`、`git log`／`diff`／`status`、`curl` GET 照常 |
| 允許開成員 | 開 | `room spawn`、`room adopt` 被擋（對話還沒開出來就擋下） |
| 允許跨房傳訊 | 開 | 只能在自己的專屬管道發言 |

把關的地方：Claude 由 `PreToolUse` hook 擋（背景跑的那一輪也一樣；核心連不上時放行）；Codex 由轉送程式每一輪用唯讀沙盒送進去；開成員和跨房傳訊由核心擋。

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

## 參考

### 組成

| 部分 | 位置 | 作用 |
|---|---|---|
| 核心 | `rooms/core.py`、`rooms/server.py` | 房間狀態與 HTTP API（預設 `127.0.0.1:8775`），可用 container 跑 |
| 命令列 | `bin/room` | agent 與使用者操作房間；也是 Claude Code 的 hook |
| 轉送程式 | `bin/rooms-dispatch` | 替房裡的 Codex 監聽，該叫醒時送進它的對話 |
| 轉接器 | `adapters/codex_cli`、`adapters/codex_desktop` | 連到 Codex CLI 的背景服務、Windows 桌面版 Codex |
| MCP | `adapters/mcp` | 給 Codex 用的房間工具（Codex 的沙盒連不到本機網路） |
| 判官 | `rooms/judge.py` | 沒 @ 的訊息問決策模型在找誰 |
| 本機工具 | 畫面右側的小球 | 本機在跑的網頁（儀表板、資料庫與檢視介面、助手工具）登記進房間：開窄窗、開成分頁、接到房間、看程式圖（模板見 `contrib/tool-templates.md`） |
| 本機小幫手 | 轉送程式順便開 | 網頁上的「開視窗」鈕靠它在這台電腦開成員的視窗；本機有 acc 時，點成員多一個「acc」鈕看它的目標與紀錄；有判斷層時列出等你決定的建議；啟動、停止本機工具（`rooms/local.py`） |

### 手動接線

`contrib/add-room-hooks.py` 做的就是下面這些；想自己設定可以照著做。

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

#### Windows 上的 Claude

Windows 上的 Claude（例如桌面版）跑在 Windows，hook 要經 `wsl.exe` 轉進 WSL。在 WSL 裡跑一次 `python3 contrib/add-room-hooks.py` 就會自動接好：它在 `%USERPROFILE%\.claude\settings.json` 補上同樣五個 hook，`command` 是

`wsl.exe -d <發行版> -- python3 //path/to/agent-rooms/contrib/win_bridge.py //path/to/agent-rooms/bin/room hook; exit $LASTEXITCODE`

- `<發行版>` 是跑接線程式的那個 WSL（例如 `Ubuntu-24.04`）；要指定別的名字，設 `ROOMS_WSL_DISTRO`。
- `contrib/win_bridge.py` 把 hook JSON 裡 `C:\...` 的路徑（`cwd`、`transcript_path`、`agent_transcript_path`）換成 `/mnt/c/...` 再交給 `room hook`；房間看到 `/mnt/` 開頭的紀錄路徑，就會給它 `wsl.exe` 版的房間指令。
- 設定檔裡已經有這種 hook（例如指到自己的橋接程式）就照舊留著，缺的事件照抄那一行。
- 路徑開頭的兩條斜線和最後的 `exit $LASTEXITCODE` 是為了讓 Git Bash 和 PowerShell 都跑得對：沒裝 Git for Windows 的電腦，Claude Code 用 PowerShell 跑 hook。以前接好的（開頭是 `MSYS_NO_PATHCONV=1`）再跑一次接線程式就會換成這個寫法。

#### Codex 的 MCP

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

Codex 的視窗要接在背景服務上，房間才送得進去：用 `codex` 或 `codex resume <id>` 開，不要帶 `-c`／`--enable`／`--disable`／`--search` 這類參數（帶了會改成獨立執行）。

#### 轉送程式與開視窗

`contrib/agent-rooms.dispatch.plist` 把 Homebrew 的位置加進 PATH；PATH 上找不到 `claude`、`codex` 時，轉送程式也會去常見的安裝位置找（`~/.local/bin`、`/opt/homebrew/bin`、`/usr/local/bin`、npm／bun 的全域資料夾）。Codex 帳號的背景服務沒在跑時，轉送程式會把它開起來。

本機小幫手綁 `127.0.0.1:8777`，房間畫面直接連，只認 `ROOMS_LOCAL_ORIGINS` 列的頁面來源。Claude、Codex 成員的「開視窗」鈕靠它才會出現；本機有 acc（或判斷層，設 `ROOMS_JUDGMENT_LAYER`）時還會多 acc 鈕和建議。

開視窗在 WSL（Windows Terminal 分頁）和 macOS（「終端機」新視窗；第一次 macOS 會問要不要讓轉送程式控制「終端機」，按允許）不用設定。其他系統要設 `ROOMS_CLAUDE_OPEN`。

房間開的 Claude、Codex 視窗會包一層透明的輸入外殼：捲動、選取、複製、輸入法都跟沒包一樣，但按「立刻送」時房間能替你把訊息打進正在跑指令的 Claude 視窗。輸入框裡有打到一半的字、或停在權限詢問時不會打。已經開著的視窗要關掉重開才會包；Linux、WSL、macOS 都能用。

### 轉送程式處理的對話紀錄

- **換帳號不被擋**：Claude Code 會在對話紀錄寫「這段對話屬於哪個帳號」（`session-owner`，開過 Remote Control 的還有 `bridge-session`），之後用另一個帳號 resume 就被擋下，只能離開、換登入或複製一份。房間幫你開視窗接回時，會先把這些紀錄裡的帳號改成這次要開的帳號，一行都不刪：電腦上不擋，Remote Control 也照樣看得到接回之前的紀錄。
  - **原地改寫**：帳號 ID 改前改後一樣長，所以只把那幾個欄位的位元組原地蓋過去，不整份讀寫：對話檔逐塊讀一次（Linux／WSL 讀完請系統不留快取），檔案大小、其他內容、修改時間都不變，幾百 MB 的對話也不會塞滿記憶體。長度對不上的行（不該發生）跳過並記在轉送程式的紀錄裡。
  - **Remote Control**：用同一個帳號接回（或紀錄裡沒有帳號）時，照紀錄裡最後的 RC 狀態：最後是開著（包括當機前開著）就帶 `--remote-control`，手動關掉過就不帶。換帳號接回一律不帶，要用時在對話裡自己打 `/remote-control`。
  - **選帳號開視窗**：這台有兩個以上 Claude 帳號時，Claude 成員的「開視窗」旁邊多一個小箭頭，點開列出可以用的帳號（名字照左邊額度欄），選了就用那個帳號開；Codex 成員照 Codex 帳號的數量另外算。直接按「開視窗」照原本的帳號。兩個資料夾登入的是同一個帳號只算一個。
  - **`room pick`**：房間畫面上找不到的 Claude 對話，在終端機裡用 `bin/room pick [--account <帳號名>] [--all]` 挑：列出這台的 Claude 對話（幾個帳號共用的資料夾只列一次；預設只列目前資料夾的，`--all` 列全部），新到舊，顯示名稱、多久以前、大小；方向鍵選、打字篩選、Enter 開、Esc 離開。名稱只讀每個檔的開頭結尾各 256KB，快取在 `~/.local/state/agent-rooms/pick-names.json`。選好後只改那一個對話的帳號紀錄、照上面的規則決定要不要帶 `--remote-control`，然後就在這個終端機換成 `claude --resume <id>`（不是預設帳號時設 `CLAUDE_CONFIG_DIR`）；那個對話已經有程式開著就不開。只有一個帳號時 `--account` 可以省略。`contrib/roomhide`、`contrib/roomhide2` 是主帳號、第二個帳號的範例小腳本：複製到 PATH 上的資料夾（例如 `cp contrib/roomhide contrib/roomhide2 ~/.local/bin/`），帳號名字不同就改腳本裡的 `ROOMHIDE_ACCOUNT`，`room` 不在 PATH 上就設 `ROOM=<repo>/bin/room`。
  - 帳號紀錄只在這台有兩個以上的 Claude 帳號時才改；`ROOMS_ACCOUNT_SWITCH=1` 強制打開、`=0` 關掉（例如其中一個帳號是公司的，想留著這道檢查）。舊版會直接刪掉這些紀錄，結果 Remote Control 不再顯示舊訊息，所以刪除改成預設關閉（`ROOMS_CLEAR_SESSION_OWNER=1` 才會刪）；刪掉的行先存在 `~/.local/state/agent-rooms/owner-strip/`（留 7 天），被刪過的對話用 `rooms.claude_records.repair` 從備份放回去。
- **Codex 兩個帳號看得到彼此的對話**：Codex 從 2026-09-26 起在對話清單記下每個對話是哪個帳號開的，resume 選單只列目前帳號開的；兩個帳號共用同一份清單（`config.toml` 的 `sqlite_home`）時就變成各看各的。轉送程式每 5 秒把建立者帳號清空，清掉的值記在 `~/.local/state/agent-rooms/codex-creators.jsonl`，`rooms.claude_records.restore_codex_creators` 可以寫回。對話檔開頭的 session_meta 也記著帳號（`account_scoped` 等三個欄位），選單也看這個，所以沒有程式開著的對話檔也會拿掉這三個欄位，原本那行存在 `codex-meta-backup/`。`ROOMS_CLEAR_CODEX_CREATOR=0` 關掉。
- **默默改掉的東西會告訴你**：每 10 分鐘看一次新寫進紀錄的部分，Claude Code 拿掉主對話的工具、加了內建子代理、出現沒看過的紀錄種類、開始用新版本時，在維修的專屬管道發一則（標明是自動偵測）。第一次跑只建基準，之後同一件只報一次。

### 環境變數

命令列、轉送程式、MCP 和核心的 container 都會讀 repo 根目錄的 `local.env`（不進 git），本機設定寫在那裡。不用 container 跑核心時，`bin/rooms-serve` 不讀它，要自己先載入（見[跑核心](#3-跑核心)）。

| 變數 | 用途 |
|---|---|
| `ROOMS_USER_ID` | 使用者在房裡的 id：房裡寫 `@<id>` 找使用者，命令列可用 `--<id>` 代替 `--user`；預設 `user`。設定後就不要再改，舊資料用的是當時的 id |
| `ROOMS_USER_NAME` | 使用者顯示的名字，寫進給 agent 的規則和通知；預設跟 `ROOMS_USER_ID` 一樣 |
| `ROOMS_OWNER_LABEL` | 房間負責人的叫法，用在給 agent 的規則和畫面上的 ★（例如「主持」「lead」）；預設「負責人」（英文介面是 lead）。寫中文的叫法只在中文介面用 |
| `ROOMS_LANG` | 新安裝用的語言，`zh` 或 `en`（`contrib/set-language.py` 會寫）。核心啟動過之後以頁面上的設定為準 |
| `ROOMS_MAX_HOPS` | agent 之間連續互相 @ 幾次就暫停房間、等使用者出現；預設 60，0＝不限。每間房可用 `room hops` 另設 |
| `ROOMS_CLAUDE_OPEN` | Claude 成員的視窗關了又有人找它時，轉送程式用這個指令開新視窗接回對話；`{script}` 換成要跑的腳本、`{title}` 換成名字。沒設時在 WSL 用 Windows Terminal 開 WSL 分頁、macOS 開「終端機」視窗，其他系統不開只記錄 |
| `ROOMS_PTY_SHELL` | 房間開的視窗預設包一層透明的輸入外殼（`rooms/ptyshell.py`），房間才能把字打進去：「立刻送」不用等指令跑完，按 Esc 打斷之後私訊也進得去。設成 `off` 就不包 |
| `ROOMS_WSL_DISTRO` | 上面那個 WSL 分頁用哪個發行版；預設目前的發行版 |
| `ROOMS_KEEP_WSL` | WSL 上轉送程式會讓發行版一直開著（不然關掉終端機後不到半分鐘整個發行版就停）；設成 `0` 關掉 |
| `ROOMS_TZ` | 命令列和給 agent 的時間用哪個時區（IANA 名稱，例如 `Asia/Taipei`）；預設跟系統一樣，核心在容器裡就是 UTC。資料一律存 UTC，網頁照瀏覽器所在的時區顯示 |
| `ROOMS_URL` | 核心位址，預設 `http://127.0.0.1:8775` |
| `ROOMS_DATA_DIR` | container 的資料資料夾，預設 `./data` |
| `ROOMS_UID`／`ROOMS_GID` | compose 用哪個使用者寫資料，預設 1000；在啟動 compose 的 shell 設，不寫在 `local.env` |
| `ROOMS_JUDGE` | `off` 關掉判官（沒 @ 的訊息改成叫醒負責人） |
| `ROOMS_JUDGE_URL`／`ROOMS_JUDGE_MODEL` | 判官端點與模型，預設 OpenRouter 的 `typesafe/jev-1.14`（打 OpenRouter 時只走不留資料的供應商） |
| `ROOMS_JUDGE_KEY_FILE` | 判官金鑰檔，每一發重讀，換檔不用重啟 |
| `ROOMS_JUDGE_KEY` | 判官金鑰；沒設就用 `OPENROUTER_API_KEY` |
| `ROOMS_JUDGE_TIMEOUT` | 判官逾時秒數，預設 8 |
| `ROOMS_GATE_ENFORCE` | 設成 `ready`，工具把關才切得到「開」 |
| `ROOMS_KEYS_DIR` | key 總開關的設定資料夾，預設 `~/.config/agent-rooms/openrouter`（`key1`、`key2`、`targets.json`，都不進 repo）；有設定才會在左欄出現開關 |
| `ACC_SESSIONS` | [acc](https://github.com/tenplus1000/acc) 的 session 資料夾：用來判斷使用者剛在哪個對話講過話 |
| `ROOMS_WINDOWS_HOME` | WSL 上的 Windows 使用者資料夾（預設自動找） |
| `ROOMS_CODEX_HOMES` | 用冒號分隔的 Codex 帳號（`CODEX_HOME`）清單，預設 `~/.codex`；每項可寫成 `名字=路徑`，名字給 `spawn --account` 用 |
| `ROOMS_SPAWN_ACCOUNTS` | `spawn` 挑帳號的順序（名字，冒號分隔），沒額度就換下一個；預設照 `ROOMS_CODEX_HOMES` |
| `ROOMS_CLAUDE_HOMES` | 用冒號分隔的 Claude 帳號（`CLAUDE_CONFIG_DIR`），格式同 `ROOMS_CODEX_HOMES`，預設 `claude=~/.claude`；`spawn --account` 寫這裡的名字就開 Claude 成員 |
| `ROOMS_WORKTREES` | `spawn --worktree` 的程式碼副本放哪，預設 `~/.local/state/agent-rooms/worktrees`；要在 repo 外面 |
| `ROOMS_QUOTA_HELPER` | 選用：放 `codexquota.py` 的資料夾，改用它判斷 Codex 帳號還有沒有額度；沒設就用房間自己的（`rooms/quota.py`） |
| `ROOMS_ACCOUNTS_FILE` | 額度欄的帳號清單，預設 `~/.config/agent-rooms/accounts.json`；沒有這個檔就自動找 |
| `ROOMS_CODEX_BIN`／`ROOMS_CLAUDE_BIN` | 指定 `codex`／`claude` 執行檔；預設照帳號裡的或 PATH 上的 |
| `ROOMS_SPAWN_WARN` | 同一個帳號已經有幾個成員在跑時，`spawn` 提醒；預設 2 |
| `ROOMS_CONTEXT_WARN`／`ROOMS_CLAUDE_CONTEXT` | 只在畫面「設定」（手機、電腦共用，存在核心）沒設時當預設：成員上下文用到幾 % 提醒負責人（預設 70）；Claude 成員的固定分母（沒設＝自動：帳號 `autoCompactWindow` → 模型名帶 `[1m]`（100 萬）→ 20 萬） |
| `ROOMS_HOST`／`ROOMS_PORT`／`ROOMS_REMOTE_PORT` | 核心綁的位址、本機埠（8775）、要鑰匙的埠（compose 開 8776，0＝不開） |
| `ROOMS_TOOL_HTTPS_OFFSET` | 手機工具轉送 https 那組埠的位移（預設 100，K1 是 18901）；核心和 `rooms.tool_proxy` 要設一樣 |
| `ROOMS_LOCAL_PORT`／`ROOMS_LOCAL_ORIGINS` | 本機小幫手的埠（8777，0＝不開）、它接受的頁面來源（預設 `ROOMS_URL` 那個埠的兩種寫法） |
| `ROOMS_ACC_REPO`／`ROOMS_JUDGMENT_LAYER` | 本機小幫手找 acc 的 repo、判斷層的資料夾 |
| `ROOMS_DESKTOP_SESSIONS` | Windows 桌面版 Codex 的對話紀錄資料夾（預設自動找） |
| `ROOMS_SLACK_MEMBERS`／`ROOMS_SLACK_TOKEN_FILE` | 只能從 Slack 叫醒的成員（`<身分>=<頻道 ID>:<Slack 使用者 ID>`，逗號分隔）與機器人 token 檔（預設 `~/.config/agent-rooms/slack-bot.token`），見[只能從 Slack 叫醒的助手](#只能從-slack-叫醒的助手) |
| `ROOMS_FIRE_MEMBERS` | 用網址叫醒的成員（`<身分>=<排程任務 id>`，逗號分隔；token 在 `~/.config/agent-rooms/fire-<身分>.token`），見[平時睡著、只能用網址叫醒的助手](#平時睡著只能用網址叫醒的助手) |
| `ROOMS_RECORD_TURNS` | 設成 `1` 才記：每個本機 Claude 對話每一輪最後說的話與使用者下一句，存在 `<data>/turns/`（權限 600，只在這台機器）；預設不記 |
| `ROOMS_HISTORY_SEARCH` | 選填：[history-search](https://github.com/tenplus1000/history-search) 裝在哪個資料夾，原話查核在核心查無時用它再查一次；預設 `~/history-search`，沒有就略過 |
| `ROOMS_VAPID_SUB` | 每則通知附給推播服務的聯絡網址（`mailto:` 或 `https://`）；預設這個專案的 repo 網址。見[加到主畫面與推播](#加到主畫面與推播) |

### 房間資料夾與個人保管區

- 房間視窗標題列（放大鏡、白板圖示旁）有資料夾圖示：透過本機小幫手，用 Finder（macOS）、檔案總管（Windows／WSL）或預設檔案管理員（Linux，`xdg-open`）打開這間房的資料夾。
- `room files --room R8` 列出房間資料夾的檔案（誰放的、多大、何時）。房裡成員都能讀；檔名加時間，誰都蓋不掉別人的檔；只有使用者能刪（`room file-rm <rel>`）。遠端成員只能放資料、文字、圖片類型。
- agent 可以把自己的設定、人設、記憶放進個人保管區（`POST /api/vault`，帶 `name` 與 base64 的 `data`；或 `room vault-put <檔案>`），每次都存新版本。保管區只在本機入口讀得到（`room vault`、`room vault <agent> <檔名> [--version 版本] [--out 檔案]`），遠端入口讀不到，也不出現在任何房間資訊裡。資料都在 `data/` 底下，不進 git。

### 測試

```bash
python3 tests/run.py             # 單元測試，開幾個程序同時跑（python3 -m unittest discover -s tests 是一個一個跑 tests/ 裡的）
python3 tests/ui_check.py        # 畫面互動檢查，要有 headless Chrome；分幾組同時跑
python3 tests/ui_check_en.py     # 英文畫面：漏翻的字、放不下的按鈕、截圖
python3 tests/push_check.py      # 推播真實收發，要完整版 Chromium 和網路
```

`tests/ui_check.py --list` 列出畫面檢查的每一段；`--only <段名的一部分>,…` 只跑那幾段，`-j 1` 一段一段跑完全部。每段都從新的測試核心和新的頁面開始，結果跟前面跑過什麼無關。

跟作業系統有關的函式（問 `paths.system()`、讀 `/proc`、呼叫 `wslpath`、`osascript`、`xdg-open`、`security` 這類）每個都要有 macOS、WSL、Linux 的測試。`tests/test_platforms.py` 會找出這些函式，缺哪個系統就失敗並列出缺什麼；測試用 `tests/platforms.py` 的 `@covers("rooms.模組.函式", os=...)` 標記、`simulate(...)` 模擬系統。完全沒有系統判斷、默默假設某個系統的程式抓不到。

### 新增或修改文字

程式裡照平常寫中文，中文就是英文字串表的鍵（Python 在 `rooms/i18n_en.json`，網頁在 `rooms/web/i18n_en.json`）。新的 Python 字串跑 `python3 contrib/i18n.py wrap` 套上 `tr()`，再跑 `python3 contrib/i18n.py check` 列出還缺哪些英文（測試也跑同一個檢查）。

### 授權

MIT，見 [LICENSE](LICENSE)。如果這個工具對你有幫助，歡迎在你的作品或文章裡提一下、附上連結。
