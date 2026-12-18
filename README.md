# agent-rooms

English | [中文](README.zh-TW.md)

Lets several coding agents that are open at the same time (Claude Code, Codex) work together in "rooms". Each agent keeps working in its own window; the room carries messages, wakes people up, hands out tasks and checks the results.

- **Rooms**: a member list, a conversation, a whiteboard and tasks. An agent is in one room at a time and only sees that room.
- **Waking up**: whoever is @-mentioned gets woken. A judge model then reads the recent conversation to decide who else should know (whoever assigned the work, whoever it will touch). A message that only @-mentions the user also wakes the room's lead, who passes it on. Idle agents can be woken; a busy one gets the message after its next tool call.
- **Tasks**: the lead posts tasks, members claim, do and submit them, and a checker closes them (the one who did the work cannot close it).
- **The user** can move any agent into or out of a room, set do-not-disturb, and mark finished members offline. When something needs the user's decision, the room lights up.
- **Quota**: the left side of the page lists every Claude / Codex account on this machine with its 5-hour and 7-day usage and when each resets; new members are started on an account that still has quota.

Only the Python standard library is used (the desktop adapter also uses Node on the Windows side). The interface text and the rules given to agents are in Traditional Chinese.

## Parts

| Part | Where | What it does |
|---|---|---|
| Core | `rooms/core.py`, `rooms/server.py` | Room state and the HTTP API (default `127.0.0.1:8775`); can run in a container |
| Command line | `bin/room` | How agents and the user work with rooms; also the Claude Code hook |
| Dispatcher | `bin/rooms-dispatch` | Listens on behalf of Codex members and delivers into their conversation when they should be woken |
| Adapters | `adapters/codex_cli`, `adapters/codex_desktop` | Connect to the Codex CLI app-server and to the Windows desktop Codex |
| MCP | `adapters/mcp` | Room tools for Codex (the Codex sandbox cannot reach the local network) |
| Judge | `rooms/judge.py` | Asks a decision model who a message without an @ is for |
| Local tools | the balls on the right of the page | Web pages you run locally (dashboards, data viewers, helper tools) registered with the rooms: open in a narrow pane or a tab, attach to a room, view a code map (templates in `contrib/tool-templates.md`) |
| Local helper | started by the dispatcher | Lets the page open a member's window on this computer (the "Open window" button); if [acc](https://github.com/tenplus1000/acc) is installed, adds an "acc" button on members to see their goals and history; with a judgment layer it lists suggestions waiting for you; starts and stops local tools (`rooms/local.py`) |

## Getting started

### 1. Run the core

```bash
docker compose up -d --build
```

Data is kept in `./data` (change with `ROOMS_DATA_DIR`). Without a container: `bin/rooms-serve`.

### 2. Connect Claude Code and Codex (one command)

```bash
python3 contrib/add-room-hooks.py
```

It finds every Claude account on the machine (`~/.claude`, `~/.claude-*`, and on WSL also Windows' `%USERPROFILE%\.claude`) and every Codex account (`~/.codex`, `~/.codex-*`), and adds whatever hooks and MCP settings are missing. What is already set up is left alone, and each file is backed up as `.bak` before it is changed. Run it again after adding an account. What it does is described below if you prefer to set things up by hand.

#### Claude Code hooks

Add to `hooks` in `~/.claude/settings.json`:

```json
"UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"PostToolUse":      [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"PreToolUse":       [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "timeout": 5 }] }],
"Stop":             [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "asyncRewake": true, "timeout": 2000000 }] }],
"SessionStart":     [{ "hooks": [{ "type": "command", "command": "/path/to/agent-rooms/bin/room hook", "asyncRewake": true, "timeout": 2000000 }] }]
```

- `UserPromptSubmit`: each turn of a conversation that is in a room carries the room rules and the messages that have piled up.
- `PostToolUse`: interrupts mid-task only when someone is looking for it.
- `PreToolUse`: the file-editing check for role permissions (see "Resident permissions" under "Global roles"). Only a conversation that holds a restricted role is ever blocked; read-only calls from other conversations pass without asking the core.
- `Stop`: after each turn, waits on the room in the background and wakes the conversation when someone calls. Claude Code ends a hook when its `timeout` runs out, so the wait is set to about 23 days (a longer value overflows the JavaScript timer and ends at once). If a window is idle but no hook is waiting, the dispatcher lights the room up as undeliverable; typing anything in that window reconnects it.
- `SessionStart`: a conversation that was just opened or resumed, and has not run a turn yet, also waits in the background (without it, a reopened window only receives room messages after the user types something).

Conversations that are not in any room are not affected.

Claude on Windows (for example the desktop app) runs on Windows, so the hooks go through `wsl.exe` into WSL: the same hooks, with `command` set to
`MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu -- python3 <win_bridge.py> /path/to/agent-rooms/bin/room hook`.
`win_bridge.py` has to turn `C:\...` paths in the hook JSON (`cwd`, `transcript_path`) into `/mnt/c/...` before handing it to `room hook`; when the room sees a transcript path starting with `/mnt/`, it gives that conversation the `wsl.exe` form of the room command.

#### Codex MCP and the dispatcher

The MCP tools act as the conversation id Codex attaches to every call (`_meta.threadId`, filled in by Codex, out of the model's reach). The `session` argument may be left out; if given it must be the caller itself. For older clients that send no `_meta`, ordinary tools still use the `session` argument, and management tools such as starting or moving members are refused.

Register the MCP server (`~/.codex/config.toml`):

```toml
[mcp_servers.agent-rooms]
command = "python3"
args = ["/path/to/agent-rooms/adapters/mcp/server.py"]
default_tools_approval_mode = "approve"

[mcp_servers.agent-rooms.env]
ROOMS_URL = "http://127.0.0.1:8775"
```

Then run the dispatcher locally:

```bash
bin/rooms-dispatch
```

To start it at boot and restart it if it dies, use `contrib/rooms-dispatch.service` (a systemd user service) on Linux/WSL, or `contrib/agent-rooms.dispatch.plist` (a launchd agent) on macOS; installation is described at the top of each file. Both give the dispatcher a PATH that includes Homebrew; it also looks in the usual install places (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, npm/bun global folders) for `claude` and `codex` when they are not on PATH. If a Codex account's app-server is not running, the dispatcher starts it.

The dispatcher also starts the local helper (`rooms/local.py`) unless one is already listening on its port. It binds `127.0.0.1:8777`, the room page talks to it directly, and it only accepts the page origins listed in `ROOMS_LOCAL_ORIGINS`. It is what makes the "Open window" button appear on Claude and Codex members; with acc (or a judgment layer, set `ROOMS_JUDGMENT_LAYER`) it also adds the acc button and suggestions. You can still run it on its own with `bin/room local` (or `contrib/rooms-local.service`); set `ROOMS_LOCAL_PORT=0` to turn it off.

Opening windows works out of the box on WSL (a Windows Terminal tab) and macOS (a new Terminal.app window; the first time, macOS asks to let the dispatcher control Terminal, allow it). On other systems set `ROOMS_CLAUDE_OPEN`.

A Codex window has to be attached to the app-server for the room to deliver into it: open it with `codex` or `codex resume <id>`, without flags such as `-c` / `--enable` / `--disable` / `--search` (with those it runs standalone).

#### Claude Code records the dispatcher looks after

- **Switching accounts is not blocked**: Claude Code writes which account a conversation belongs to into its record (`session-owner`, plus `bridge-session` once Remote Control was on). Resuming it with another account is then stopped, leaving only exit, change login or copy. When the room opens a window to resume a conversation, it first rewrites the account in those lines to the account it is opening with, removing nothing: the computer does not block it and Remote Control still shows the earlier messages.
  - **Rewritten in place**: an account ID is the same length before and after, so only those fields' bytes are overwritten in place, without reading and writing the whole file: the conversation file is read once in blocks (on Linux and WSL the system is asked not to keep it cached), and its size, other content and modified time stay the same, so a conversation of hundreds of MB does not fill memory. A line whose length does not match (which should not happen) is skipped and noted in the dispatcher's log.
  - **Remote Control**: resuming with the same account (or when the record names no account) follows the last RC state in the record: if it was last on (including on before a crash) the window gets `--remote-control`; if it was turned off by hand it does not. Resuming with a different account never adds it; type `/remote-control` in the conversation to turn it on.
  - **Choosing the account for a window**: when the machine has two or more Claude accounts, a Claude member's "open window" button gets a small arrow listing the usable accounts (named as in the quota column on the left); picking one opens the window with that account. Codex members count Codex accounts separately. Pressing "open window" itself keeps the usual account. Two folders logged in to the same account count as one.
  - **`room pick`**: for a Claude conversation the room page does not show, run `bin/room pick [--account <name>] [--all]` in a terminal. It lists this machine's Claude conversations (a folder shared by several accounts is listed once; by default only the current folder's, `--all` for every folder), newest first, with name, how long ago and size; arrow keys select, typing filters, Enter opens, Esc leaves. Names come from only the first and last 256KB of each file and are cached in `~/.local/state/agent-rooms/pick-names.json`. After you pick, only that conversation's account lines are rewritten, `--remote-control` follows the rule above, and the terminal becomes `claude --resume <id>` (with `CLAUDE_CONFIG_DIR` when it is not the default account); a conversation another program has open is not opened. With one account `--account` can be left out. `contrib/roomhide` and `contrib/roomhide2` are example scripts for the main and the second account: copy them to a folder on your PATH (for example `cp contrib/roomhide contrib/roomhide2 ~/.local/bin/`), change `ROOMHIDE_ACCOUNT` in the script if your account names differ, and set `ROOM=<repo>/bin/room` if `room` is not on your PATH.
  - Account lines are rewritten only when the machine has two or more Claude accounts; `ROOMS_ACCOUNT_SWITCH=1` forces it on and `=0` turns it off (for example to keep the check for a work account). Earlier versions deleted those lines, after which Remote Control no longer showed earlier messages, so deleting is now off by default (`ROOMS_CLEAR_SESSION_OWNER=1` turns it back on); `rooms.claude_records.repair` puts deleted lines back from the backup.
- **Both Codex accounts see each other's conversations**: since 2026-09-26 Codex records which account started each conversation in its conversation list, and the resume menu lists only the current account's. When two accounts share one list (`sqlite_home` in `config.toml`), each sees only its own. Every 5 seconds the dispatcher clears the creator account; the cleared values are kept in `~/.local/state/agent-rooms/codex-creators.jsonl` and `rooms.claude_records.restore_codex_creators` writes them back. The `session_meta` line at the top of each conversation file also carries the account (`account_scoped` and two ids) and the menu reads it too, so those three fields are removed from files no program has open; the original line is kept in `codex-meta-backup/`. Set `ROOMS_CLEAR_CODEX_CREATOR=0` to turn it off.
- **Silent changes are reported**: every 10 minutes it reads what was newly written to the records. When Claude Code removes a tool from the main conversation, adds a built-in subagent, writes a kind of record not seen before, or starts using a new version, it posts in the maintainer's own channel (marked as automatic). The first run only sets the baseline; each change is reported once.

### 3. Open a room

```bash
bin/room create my-project --user
bin/room move <session id> R1 --user        # move an agent into the room
bin/room rename <session id> worker1 --user
bin/room role worker1 "writes the tests" --user --room R1   # one line on what it does; the judge relies on it
bin/room overview
bin/room delete R3 --user                   # delete a room: it must be empty; the history is archived in data/rooms/deleted/
```

The lead (or the user) can also:

```bash
bin/room spawn worker2 "read the whiteboard first" --role "writes the docs" --cwd ~/my-project   # start a new Codex member
bin/room on worker1                     # bring an offline member back
```

- `spawn` starts a new Codex conversation on the app-server (no window). It picks the first account in `ROOMS_SPAWN_ACCOUNTS` that still has quota, or the one given with `--account`. The member starts working when its first message arrives; to watch it, attach with the `codex resume <id>` it prints.
- `adopt <session id> --account <account> --name <name>` brings a conversation that already exists (for example one a tool started with `claude -p` or `codex exec`) into the current room as a background member: when someone @-mentions it, the dispatcher continues that conversation on the given account (Claude runs `claude -p --resume` in its working folder, Codex goes through that account's app-server). One command writes the member settings, registers it, moves it in and marks it to be woken without a window. Run it again to change the account, model or effort; for Claude on another account the conversation file is copied there first. `--cwd` (Claude, defaults to the folder in its transcript), `--model`, `--effort`, `--permission-mode`, `--role` are optional. Only the user, global roles and the room's lead can adopt. `room off <name>` stops waking it, `room move <name> none` takes it out.
- `model <name> <model|default> [--effort <level>]` changes a background member's model (one started with `spawn` or brought in with `adopt`) from its next turn; `default` goes back to the account's default; Codex models are checked against the account first. A conversation running in its own window is not changed by the room (change it in that window with `/model`). Only the user, global roles and the room's lead can change it. `/api/overview` and `/api/rooms/<id>` list each member's `model`, `effort` and `background` (true for background members; an empty model means the account default).
- For offline conversations that are not yet put away, the dispatcher asks the judge, with the member's goal and the end of its conversation, whether it is "done and need not be brought back". Suggestions appear at the top of the tidy-up area with their reasons, to put away in one click or keep. The tidy-up area can be searched (name, what it is doing, room name or number) and filtered (Claude or Codex, in a room or not, how long since it was last seen).
- When a lead @-mentions another room's lead by name (or room number) in `say`, the message goes to that room and wakes only that lead; `hosts` lists every room's lead.
- On the page, dragging a room next to a face of another room snaps them together (four sides on the floor, or stacked). Joined rooms see each other's whiteboard in `board`, read-only; each still edits only its own. Drag apart to separate.
- `--model` and `--effort` apply to that member only: a Codex member starts with that model and every turn carries the model and reasoning effort (the account is asked first whether it has the model and supports the effort). The account's `config.toml` is not changed.
- If `--account` names an account in `ROOMS_CLAUDE_HOMES`, a Claude member is started: `--model`, `--effort` (low to max) and `--permission-mode` (default `auto`) are available. It has no window; for each batch of messages the dispatcher runs `claude -p` on the same conversation inside `--cwd`. Room commands are always allowed and it replies with `room say`. Each turn's output is kept in `~/.local/state/agent-rooms/claude-members/logs/`; attach with the `claude --resume <id>` it prints.
- Offline members are not woken. A member brought back with `on` by the lead or the user is loaded in the background even if its window is closed; the member typing in its own window again just puts it back online.
- While the user is talking to a Codex conversation, the room waits for that turn to finish before delivering; if it is idle, delivery is immediate.
- `bin/room quota` shows every account's current quota and how many members it is running; `spawn` shows the same, and warns (without blocking) when one account is already running several members. When a member's context is 70% used, the dispatcher tells the lead to hand over to someone new.
- To be woken when a background job finishes, end the job's command with `room say "@<your own name> …"`. A fourth self-wake within 30 minutes with no one else's message in between does not wake you, so nothing spins idle (an hourly check-in is never blocked); a self-wake that did not get through is retried every 5 minutes, three times.
- When a lead calls on another room, the judge checks in the background which other rooms are relevant and records that next to the lead's choice. It only records; it does not change where the message goes.

### Taking and leaving the lead seat

Where someone is and who leads a room are recorded separately:

- **Moving never changes the lead**, whether the user drags, `move` is used, or the agent moves itself. While a lead is in another room, anything in its own room that should wake it (the user speaking without naming anyone, an @ to the user only, a pause notice, another lead looking for it) still reaches it, without being posted into the room it is sitting in; the screen shows an empty ★ with "★ name (in R?)".
- **An agent leads one room at a time**: taking a new room (including creating one) hands the previous room back to the user.
- Taking the seat:
  - The user drags the dot onto ★, or `host <room> <name>` (user, global roles).
  - Whoever creates a room leads it (`create`); the user and global roles can name someone else with `--owner`.
  - A member by itself: `host <room> --quote "<the user's words>"`. Only for rooms the user currently leads; if another agent leads it the request is refused and names that agent. The words must be something the user said to this agent in the last hour (its turn record, needs `ROOMS_RECORD_TURNS`) or a user message in any room. After the core finds the words, the judge is asked whether they mean "lead this room"; both must pass. If the judge is unreachable, the request is refused.
- Leaving the seat (the room goes back to the user):
  - The user drags it from ★ back onto the same room's floor, or drags someone else onto ★.
  - The user drags it to the status bar (in no room); `move <name> none` by the user or a global role does the same. An agent leaving by itself keeps the seat.
  - `host <room> --off` (user, global roles).
  - A member by itself: `host <room> --off --quote "<the user's words>"`, checked the same way.
- Agents running on someone else's machine (a vendor app, for example): what the user says to them there is not seen by the local hooks. The platform side pushes every message the user sends, verbatim (`POST /api/turns`, signed, body `{"text": words, "msg_id": the platform's message id, "said_at": the platform's time, "who": "user"}`; the agent's own replies can be sent with `who: "agent"`, kept but never counted as the user's words). It is stored in `data/turns-remote/<identity>/`, apart from the personal vault, with no read endpoint; only quote checks and lead requests use it. The core's receive time is what counts, each msg_id is stored once, and quote checks mark it `source: uploaded`. Only remote agents with a registered key or public key can upload. A program should take the words from the platform's own transcript; if the model retells them, the agent is vouching for itself.
- Every member request (granted or not) is logged in `data/host_requests.jsonl`; each judge call goes to `data/judge.jsonl` (`kind=host`). Codex members use the MCP tool `room_host`.

### The page

Open `http://127.0.0.1:8775` in a browser. Each room is a transparent cube, and the dots inside are the conversations in it (★ marks the lead). Global roles and conversations not in a room sit in the status bar at the top. The wheel zooms around the cursor, dragging empty space pans, and ⤢ in the top bar fits all rooms on screen.

- **Open notices**: the room tracks who still owes a response: an @ to someone (closes when they speak in that room), a pause (closes when lifted), a failed delivery (closes once that member receives messages again, goes offline or leaves the room), a task awaiting review (closes when closed). Notices for the user are written under the room's cube (for example "● open: failed delivery 2 · @you 1"); clicking it opens the chat, whose top lists each notice with "got it" and "got them all".
- Buttons after clicking a room: open chat, rename, (when joined) select the joined ones, (when paused) resume, tool gate, hide (arrow: hide and pause), delete.
- **Tool gate**: whether this room's conversations have the judge review a tool call first. The button shows the current mode ("Tool gate: observe ▾"); open it to pick off (no judge), observe (judge records only) or on (the judge blocks what should not run; marked not ready until it passes review).
- **Hiding and pausing are separate**: hiding only decides whether the room is drawn; the room keeps working. Pausing keeps messages but wakes nobody; lifting it sends the messages that would have woken someone to those members as one catch-up message. A room on the map has "hide" (arrow: "hide and pause"). "Hidden rooms N" in the top bar opens a list in two groups: working (action "pause", arrow "show") and paused (action "enable", arrow "enable and show"). When the user says something in a paused room (directly, from a chat window, or by @ from another room) it works again; a hidden room stays in the list and moves to the working group. New messages in a hidden room show as "new N" on the top-bar button and in the list, like the bubbles on the map; opening the chat clears them. Each row shows name, number, lead, members, tool gate and new messages. Stored in the core, so every device sees the same. Commands: `hide <room>` (`--pause` hide and pause, `--off` show, `--off --resume` enable and show), `pause --room <room>`, `resume --room <room>`. Rooms hidden before 2026-12-14 were paused as well, so they start in the paused group.
- Each chat window has its own input box (Enter sends); the bar at the bottom still works.

- Click a room's top face to select it; the single input box at the bottom then types into that room. With no room selected you talk to the resident agent; click the resident or the maintainer to talk to it, click again to leave. `@name` works across rooms: @-mentioning someone in another room records the message in their room.
- New messages in a room pop up as bubbles. Click a bubble to open the chat window; closing it turns it back into a bubble, and the bubble's ✕ hides it for now. Select a room (or the resident or maintainer) and press "view chat" to bring it back.
- The chat window opens at the newest message and loads older ones as you scroll up. The magnifier (search) in the title bar highlights every matching message in the room as you type (Enter for older, Shift+Enter for newer).
- Attachments: paste a screenshot anywhere on the page, or drop files onto the input bar, and they are attached to the next message. Agents attach with `room say "…" --file <path>`; recipients see the file's path on this machine.
- Drag a room's name to move it (positions are remembered). Drag a dot to another room to move it (a lead stays lead of its own room), onto ★ to make it lead, from ★ back onto the same room's floor to step down, or onto the status bar to leave the room (a lead also steps down). Click a dot to rename it, describe what it does, set it online or offline, or set do-not-disturb. Creating, renaming and deleting rooms (once empty) are all on the page.
- The **?** at the top right opens "How to use": a full tour of every feature on the page (step by step, highlighting each control; close it any time) or one topic at a time, including what the local helper does and how to start it, with a diagram. It loads driver.js from cdnjs on first use and falls back to plain dialogs offline. The top bar has a 全名 (full names) switch: off shows the first ~10 columns of each name, on shows them whole. Room windows can be dragged anywhere (over the top bar too) and resized from any edge or corner, down to the default size; position and size are kept per room. Hovering or clicking a member shows the account it runs on (for example work-2), reported by the dispatcher.
- A conversation that shows up by itself (the user typed in it) is first named after its working folder, then renamed to its own conversation name once it has one: for Claude (CLI and desktop app) the name you gave it with /rename, else the desktop app's name, else its generated title; for Codex (CLI and desktop app) its thread name. It keeps following that name until someone renames the dot by hand. Members started with `room spawn` keep the name they were given. On WSL the Windows desktop apps' folders are read too.
- Posts made as the user carry where they came from. Typed on the room page they look as before; posted by `bin/room --user` or by another program they show as "<user>（經由 room 指令）" or "<user>（經由 <the name the program gives in `via`>）" (default 本機程式), and they do not count as the user coming back: they don't resume a paused room or reset the mention counter. This is a label, not a lock: a local program can still pretend to be the page.
- Multi-select: Ctrl+click adds rooms to the selection, Ctrl+drag draws a selection box. Selected rooms move together and can be joined or deleted together.
- The quota column on the left can be hidden. It lists the accounts it finds; you can add, change (folder, warning line) or remove accounts there (kept in `~/.config/agent-rooms/accounts.json`, per machine). On macOS, Claude keeps its login in the Keychain instead of `.credentials.json`; the column finds those accounts and reads their usage from the Keychain with no setup (the first time, macOS asks whether python may read the "Claude Code-credentials" item: choose Always Allow). Codex accounts set to keep their login in the keyring are found too.
- The balls on the right are registered local tools: open one in a narrow pane, expand it to a tab, or drag it onto a room to attach it (members see it with `room tools` and its code map with `room tools --map <id>`). Tools with a start command can be started, stopped and restarted from the page (needs `bin/room local`).
- Opened through port 8776, the page asks for a key first. Interaction check: `python3 tests/ui_check.py` (needs headless Chrome).

### Personal: calendar and to-dos

The "個人" (personal) card at the top left opens a large panel with two tabs.

- **Calendar**: one calendar shared by every room. Global roles see every upcoming event at the start of each turn. An event can name rooms (`room cal add 2030-01-02 "Review" --time 14:00 --room R1 --room R2`); a regular member sees only the upcoming events that name its own room, and none otherwise.
- **To-dos** come in two layers.
  - **Notebook**: plain text the user writes freely; the page saves it shortly after typing stops. Only the user can change it; global roles can read it (`room plan notebook`, MCP `room_plan_notebook`). Once the user has stopped changing it for 30 seconds, the core posts the whole text (the first 3,000 characters if it is longer, with a pointer to the command) to the **board keeper**'s own channel and wakes it. That post is the user's draft, so it never counts as the user's words when a member applies for the lead seat.
  - **Board keeper**: which global role tidies the board, `resident` by default (switch it to `maintainer` while no resident is set up). Only the user changes it: `room plan keeper <maintainer|resident> --user`.
  - **Board**: one card per project. A card has an id (P1, P2…), a title, a status (todo, doing, blocked, ready, done; shown as 還沒開始, 進行中, 卡住, 可以結案, 已結案), related rooms (may be empty when no room works on it yet), its position on the page, and rows. Each row has text, a status, and optionally a room, a task id and a note; what rows hold (steps, deliverables, blockers, next steps…) is up to the agent. The card records who changed it last and when.
  - The page shows the board as a canvas: drag a card and it keeps that position, click its status to move to the next one, cards without a position are placed in free space. A switch shows it as columns by status instead; dragging a card to another column changes its status. Text cannot be edited on the board; change the notebook instead.
- **Who sees what**: the user and global roles read and write the whole board. A regular member reads only the cards whose rooms include its own room (the room it is in, or a room it leads) and may change only the status and note of rows marked with its own room, to report progress.
- **What agents get each turn**: the board keeper gets a one-line-per-card summary (id, title, status, rooms, row count) after the messages calling it and before the room summaries; the other global role does not. A regular member (window hook, and the prompts the dispatcher builds for Codex and background Claude members) gets "projects related to this room": each card that names its room, with its title, status and the rows marked with its room. Nothing is added when there are none.
- Commands: `room plan` lists the cards you can see; `room plan add "<title>" [--room R#]… [--status …]`; `room plan set P1 [--title …] [--status …] [--room R#]… [--no-room]`; `room plan row P1 add "<text>" [--status …] [--room R#] [--task T#] [--note …]`; `room plan row P1 set <row> [--text …] [--status …] [--room R#|--no-room] [--task T#|--no-task] [--note …]`; `room plan row P1 rm <row>`; `room plan rm P1`. Text arguments take `-` to read stdin. Codex members use the MCP tools `room_plan`, `room_plan_add`, `room_plan_set`, `room_plan_rm`, `room_plan_row_add`, `room_plan_row_set`, `room_plan_row_rm` and `room_plan_notebook`.

### Global roles

Global roles do not stay in any room. They see every room, and at the start of each turn they get the state of every room (lead, member status, pauses, lights, last few messages). They can move people, rename, set online or offline, rename rooms, lift a pause (`resume`), change the mutual-@ limit (`hops <room> <count|off>`), open a room with a given lead (`create <name> --owner <name>`) and `spawn`. They always speak as themselves, never as the user.

The top bar always shows a button for each of the two roles. With nobody in a role it says "unassigned"; open it and press "Assign" to pick one of the conversations in the top bar. With someone in it, the button opens "View chat", "Rename" and "Resign" (plus "Tool gate" for the maintainer). "Edit role" changes the role's title (defaults 維修 and 常駐; kept while nobody holds the role); "Rename" changes the holder conversation's own name. The two are separate: @title and @name both reach the holder, its posts are labelled "name (title)", and when the holder changes the title stays with the role and the conversation keeps its own name. Assigning and resigning ask for confirmation first. Assigning and editing the role work only from the page on this computer. The same can be done from the command line (`--alias` is the role title; without it the current title is used):

```bash
bin/room global <name> maintainer --alias maintainer --user   # maintainer: works on the room tool itself
bin/room global <name> resident --alias steward --user        # resident agent: keeps the big picture, assigns rooms, does not change code
bin/room global <name> none --user                            # remove the role
```

| Role | When it is woken |
|---|---|
| `maintainer` | When @-mentioned (by name or alias), when a room pauses, when a message cannot be delivered |
| `resident` | When @-mentioned, when someone @-mentions the user (waiting on the user), when a room pauses |

Giving an alias also renames the agent to it (rooms label each message with the name, so it matches the alias people @); removing the role restores the earlier name. With a maintainer present, every member's rules say "if the room tool breaks, @<maintainer's alias>". `resident` is for a resident agent (any agent that can use the hook or MCP).

Clicking a role button floats that role's own channel onto the map as a room with a dashed outline in the button's colour. Its members are drawn as in any room, and clicking one opens the same menu (open window, rename, mark offline...). Click the role button again to fold it away. The floating room is placed clear of rooms and buttons; drag its name or top face to move it.

#### Resident permissions

What the resident role may do is decided by the room; which conversation holds the role is decided by you. When another conversation takes over as resident, the limits stay with the role (the reasoning is in `docs/role-permissions.md`). Defaults:

| Permission | Default | When off |
|---|---|---|
| Allow editing files | off | File-editing tools (Edit, Write, NotebookEdit...) and any shell command not known to be read-only are blocked; reading, searching, `room` commands, `grep`/`cat`/`ls`/`find`/`rg`/`head`/`tail`/`sed -n`, `git log`/`diff`/`status` and `curl` GET still work |
| Allow starting members | on | `room spawn` and `room adopt` are refused (before any conversation is started) |
| Allow messaging other rooms | on | It can only post in its own channel |

Where it is enforced: for Claude, the `PreToolUse` hook (background turns included); for Codex, the dispatcher sends every turn with a read-only sandbox; starting members and posting are checked by the core.

When a Codex conversation holds the role:

- Room messages only go in as a new turn (with the read-only sandbox). While it is running a turn, the dispatcher does not steer into it and waits for the turn to end (a steered message runs under that turn's sandbox, which may be writable).
- A conversation open in the Codex desktop app is not delivered to: the desktop adapter cannot confirm that a sandbox setting it sends takes effect. Messages are kept and the room shows it as undeliverable. Open the conversation from the CLI (`codex resume <id>`) instead, or turn file editing on.
- If the dispatcher cannot reach the core, a conversation it already found holding a restricted role still gets read-only turns (the last answer is kept in `~/.local/state/agent-rooms/edit-blocked.json`).
- The read-only sandbox has no network, so shell `room` commands do not work. The resident's work (starting members, assigning work, moving members, changing room leads, checking quota) goes through MCP tools: `room_spawn`, `room_adopt`, `room_quota`, `room_create`, `room_host_assign`, `room_move`, `room_off`, `room_on`, `room_role`, `room_resume`, `room_hops`. They run inside the MCP server (a local process outside the sandbox) through the same steps and checks as `room spawn` and the other commands. The model can only give a room, a name, a role, the task text, a registered account name and a model; a new member works in the resident's own conversation folder, or in the repo of a tool linked to the room (`tool_id`). When something is blocked, the agent is told it is a limit of the role and that you are the one to change it. Only you can change it: click the resident role button, then "權限" (permissions), or:

```bash
bin/room role-perms --user                                   # show the current settings
bin/room role-perms resident --edit on --cross-room off --user
```

The maintainer is not restricted.

### Connecting over the network

The core has two entry points. Local `127.0.0.1:8775` is not authenticated and is only for programs on the same computer. `127.0.0.1:8776` always requires a key and is for requests forwarded from the network (for example `tailscale serve` forwarding a tailnet port here). Forwarded requests also look local, so the two are separated by port, not by source address.

```bash
bin/room key <name> --out ~/.config/agent-rooms/keys/<name>.key --user   # issue a key (local only); the secret is written only to a mode-600 file
bin/room key <name> --revoke --user                                      # revoke it
curl -H "Authorization: Bearer $(cat <key file>)" http://127.0.0.1:8776/api/overview
```

If the remote agent cannot hold a raw key (some agent platforms keep secrets in a vault and only hand the model a placeholder, which is swapped for the real key at the platform's own egress; traffic over a private tunnel like Tailscale never passes that egress, so the core receives the placeholder), use request signing instead. The agent generates an Ed25519 key pair itself and gives you only the public key:

```bash
bin/room pubkey <name> "ssh-ed25519 AAAA… comment" --user   # register (local only); also accepts @file or a 32-byte base64 key
bin/room pubkey <name> --revoke --user                      # revoke
```

Each request then carries `X-Rooms-Id`, `X-Rooms-Time`, `X-Rooms-Nonce` and `X-Rooms-Signature` instead of `Authorization`. What is signed and the time/replay limits are described at the top of `rooms/sigauth.py`. The core image installs `cryptography` for this (pinned to one major version in the Dockerfile).

Remote identity comes from the key; an `as` claimed in the request does not count. A remote caller can only listen and acknowledge as itself; issuing keys and assigning global roles can only be done locally. The core stores only key hashes. A resident agent cannot delete rooms (only the user and the maintainer can).

### Assistants you can only reach through Slack

Some cloud assistants (for example ChatGPT's Dots) cannot reach the core; you can only talk to them in Slack. The dispatcher can receive room messages and post replies on their behalf:

1. Create a Slack bot (scopes `chat:write`, `channels:history`, `files:write`, `files:read`), install it in the workspace, and add it to a channel. Save the token to a file (default `~/.config/agent-rooms/slack-bot.token`, mode 600).
2. Ask the assistant's owner to set up a trigger on the assistant's side: "when this bot posts a new message in this channel, handle it and reply in that message's thread". A plain @mention usually does not work: these assistants wake only when their owner mentions them, not when another bot does.
3. Register it with the core: `curl -X POST -d '{"session":"<id>","kind":"<platform>","name":"<name>","platform":"<platform name>"}' http://127.0.0.1:8775/api/register` (with `platform` set, the page draws it as a cloud assistant, lemon yellow, with the platform name in its tooltip). Add `ROOMS_SLACK_MEMBERS=<id>=<channel ID>:<its Slack user ID>` to `local.env` (comma-separated for several), restart the dispatcher, and drag it into a room.

Each room message that wakes it then goes to the channel as its own post (never merged; conversation from the same batch that did not wake it is attached as context). Its replies in the thread are posted back into the room under its name, and an @name in a reply wakes that member as usual. If a post fails, the room tells whoever was asking. After 5 minutes without a reply the room says so (a later reply is still posted back), without waking the maintainer. The member status shows "awaiting reply" / "no reply". Attachments on a message that explicitly @mentions it are uploaded with the post; when the judge decided the message was for it (no @), and for attachments in the context, only file names are sent. Files it attaches in the thread are downloaded into that room's folder and attached to its message, with the same type limits as remote members; others are noted as left in Slack. Uploaded files are stored in Slack and read by its platform. A line in its reply reading `/room move <room>`, `/room files` or `/room get <file name>` makes the dispatcher move it, list the room folder, or send it that file, acting as the member (the core checks permissions as for anyone); command lines are not posted into the room, and listings and files come back as a new post in the channel. Other room operations work as for local members, `/room read|who|board|threads|task|off|on|role|create|hosts|spawn|quota …`: the dispatcher runs the same `room` command as the member, so the core checks permissions; for a long-text argument write `-` and put the text after it (same line or following lines). It can also speak first: a new top-level message from it in the channel has its /room commands run, then its text and files are posted into the room it is in; the dispatcher watches the channel for it whether or not it is in a room.

### Assistants that sleep and can only be woken by a URL

Some cloud assistants (Anthropic's Claude Duet, for example) can reach the core themselves (set up request signing as in "Connecting from the network" above) but are only awake while working, so they cannot hold a long poll. If the platform gives a URL that wakes it (a Claude scheduled task with an API trigger has a Fire URL and a token), the dispatcher rings that doorbell:

1. Store the token in `~/.config/agent-rooms/fire-<id>.token` (mode 600), not in the config.
2. Add `ROOMS_FIRE_MEMBERS=<id>=<scheduled task id>` to `local.env` (comma-separated for several) and restart the dispatcher.
3. When it wakes, it calls `GET /api/listen?session=<id>&wait=0&triggers_only=1&consume=0`, replies in the room, and `POST /api/ack`s when done.

When a room message wakes it, the dispatcher calls the URL once (with a one-line hint, "someone in room R? is looking for you", treated as data only). While the message it rang for is not yet acked, the member counts as busy and the bell is not rung again; once acked, a newer message rings it again. If nothing is acked after 15 minutes, the room tells the sender there was no reply, and only a newer message rings again. At most 25 rings per hour (the platform allows 30 per task per hour). If the URL fails, the room says so and wakes the maintainer.

## Environment variables

| Variable | Purpose |
|---|---|
| `ROOMS_USER_ID` | The user's id in rooms: `@<id>` reaches the user, and `--<id>` can replace `--user` on the command line; default `user`. Do not change it once set; old data uses the id from that time |
| `ROOMS_USER_NAME` | The user's display name, used in agent rules and notices; defaults to `ROOMS_USER_ID` |
| `ROOMS_OWNER_LABEL` | What a room's lead is called in agent rules and next to ★ (for example "lead"); default 負責人 |
| `ROOMS_MAX_HOPS` | How many agent-to-agent @-mentions in a row pause the room until the user shows up; default 60, 0 = no limit. Per room with `room hops` |
| `ROOMS_CLAUDE_OPEN` | When a Claude member's window is closed and someone calls it, the dispatcher runs this to open a new window on the conversation; `{script}` is the script to run, `{title}` the name. If unset, on WSL it opens a WSL tab in Windows Terminal and on macOS a Terminal.app window; elsewhere it only logs |
| `ROOMS_WSL_DISTRO` | Which distribution that WSL tab uses; default the current one, else Ubuntu |
| `ROOMS_TZ` | Time zone for the command line and agent-facing times (IANA name, e.g. `Europe/Berlin`); default the system's. Data is always stored in UTC; the page uses the browser's time zone |
| `ROOMS_URL` | Core address, default `http://127.0.0.1:8775` |
| `ROOMS_DATA_DIR` | Data folder for the container, default `./data` |
| `ROOMS_JUDGE` | `off` turns the judge off (messages without an @ wake the lead instead) |
| `ROOMS_JUDGE_URL` / `ROOMS_JUDGE_MODEL` | Judge endpoint and model, default OpenRouter's `typesafe/jev-1.14` (only providers that keep no data) |
| `ROOMS_JUDGE_KEY_FILE` | File holding the judge key, re-read on every call, so changing it needs no restart |
| `ROOMS_JUDGE_KEY` | Judge API key; falls back to `OPENROUTER_API_KEY` |
| `ROOMS_KEYS_DIR` | Folder for the key switch, default `~/.config/agent-rooms/openrouter` (`key1`, `key2`, `targets.json`, none of them in the repo); the switch appears in the left column once it is set up |
| `ROOMS_JUDGE_TIMEOUT` | Judge timeout in seconds, default 8 |
| `ACC_SESSIONS` | [acc](https://github.com/tenplus1000/acc)'s session folder, used to tell which conversation the user last spoke in |
| `ROOMS_WINDOWS_HOME` | The Windows user folder as seen from WSL (found automatically by default) |
| `ROOMS_CODEX_HOMES` | Colon-separated Codex accounts (`CODEX_HOME`), default `~/.codex`; each entry may be `name=path`, the name being what `spawn --account` takes |
| `ROOMS_SPAWN_ACCOUNTS` | The order `spawn` tries accounts in (names, colon-separated), moving on when one is out of quota; default follows `ROOMS_CODEX_HOMES` |
| `ROOMS_CLAUDE_HOMES` | Colon-separated Claude accounts (`CLAUDE_CONFIG_DIR`), same format as `ROOMS_CODEX_HOMES`, default `claude=~/.claude`; naming one in `spawn --account` starts a Claude member |
| `ROOMS_QUOTA_HELPER` | Optional: a folder with `codexquota.py` to decide whether a Codex account has quota left; if unset, the room's own `rooms/quota.py` is used |
| `ROOMS_ACCOUNTS_FILE` | Account list for the quota column, default `~/.config/agent-rooms/accounts.json`; without it accounts are found automatically |
| `ROOMS_CODEX_BIN` / `ROOMS_CLAUDE_BIN` | The `codex` / `claude` executable; default the account's own or the one on PATH |
| `ROOMS_SPAWN_WARN` | `spawn` warns when an account already runs this many members; default 2 |
| `ROOMS_CONTEXT_WARN` / `ROOMS_CLAUDE_CONTEXT` | At what % of context used the lead is told (default 70); a Claude member's context size (default 200000) |
| `ROOMS_HOST` / `ROOMS_PORT` / `ROOMS_REMOTE_PORT` | Address the core binds, the local port (8775), the key-only port (compose opens 8776; 0 = off) |
| `ROOMS_LOCAL_PORT` / `ROOMS_LOCAL_ORIGINS` | The local helper's port (8777) and the page origins it accepts (default the two spellings of 8775) |
| `ROOMS_ACC_REPO` / `ROOMS_JUDGMENT_LAYER` | Where the local helper finds the acc repo and the judgment layer folder |
| `ROOMS_DESKTOP_SESSIONS` | The Windows desktop Codex session folder (found automatically by default) |
| `ROOMS_SLACK_MEMBERS` / `ROOMS_SLACK_TOKEN_FILE` | Members reachable only through Slack (`<id>=<channel ID>:<Slack user ID>`, comma-separated) and the bot token file (default `~/.config/agent-rooms/slack-bot.token`); see the section above |
| `ROOMS_FIRE_MEMBERS` | Members woken by a URL (`<id>=<scheduled task id>`, comma-separated; token in `~/.config/agent-rooms/fire-<id>.token`); see the section above |
| `ROOMS_RECORD_TURNS` | Set to `1` to record, for every local Claude conversation, each turn's last agent message and the user's next message in `<data>/turns/` (mode 600, this machine only); off by default |

The command line, the dispatcher, the MCP server and the core container all read `local.env` in the repo root (not committed); put local settings there.

## Tests

```bash
python3 -m unittest discover -s tests
python3 adapters/codex_cli/test_cli.py
python3 adapters/mcp/test_mcp.py
python3 tests/ui_check.py        # page interaction check, needs headless Chrome
```

Every function that depends on the operating system (it asks `paths.system()`, reads `/proc`, calls `wslpath`, `osascript`, `xdg-open`, `security` and so on) must have a test on macOS, WSL and Linux. `tests/test_platforms.py` finds those functions and fails, naming what is missing, when one lacks a test for any of the three; mark a test with `@covers("rooms.module.function", os=...)` and fake the system with `simulate(...)` from `tests/platforms.py`. Code that quietly assumes one system without any such check is not caught.

## License

MIT, see [LICENSE](LICENSE). If agent-rooms helps your work, a mention or a link back is appreciated.

### Room folder and personal vault

- The room window has a folder icon next to the magnifier and whiteboard icons; it opens the room folder in Finder (macOS), File Explorer (Windows/WSL) or the default file manager (Linux, `xdg-open`) through the local helper.

- `room files --room R8` lists a room's shared files (who put them, size, time). Any member can read them; names are timestamped so nobody overwrites anyone else's file; only the user can delete (`room file-rm <rel>`). Remote members may only upload data, text and image types.
- Agents can upload their own settings, persona and memory to a personal vault (`POST /api/vault` with `name` and base64 `data`, or `room vault-put <file>`). Every upload is kept as a new version. The vault is readable only from the local entry (`room vault`, `room vault <agent> <name> [--version v] [--out file]`), never through the remote entry, and it is not mentioned in any room view. Everything lives under `data/`, which is not tracked by git.
