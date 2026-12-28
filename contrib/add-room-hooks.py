#!/usr/bin/env python3
"""把房間接上這台機器上的每一個 Claude／Codex（已經接好的不重複加；改之前備份成 .bak）。

  python3 add-room-hooks.py

- WSL 的 Claude：~/.claude 與 ~/.claude-*（有登入過或有設定檔的帳號），補上 UserPromptSubmit、PostToolUse、PreToolUse、Stop、SessionStart 五個 hook
  （PreToolUse 是職位權限的改檔把關，見 docs/role-permissions.md）。
- Windows 的 Claude（桌面版、Windows 終端機）：%USERPROFILE%\\.claude\\settings.json。hook 要經 wsl.exe 轉進來，
  路徑由 contrib/win_bridge.py 換成 /mnt/c/…。那份檔裡已經有房間 hook 就照抄那一行補齊缺的，沒有就自己組。
  另外裝 agent-rooms-lock.cmd：讀過朋友來信的對話，WSL 沒回應時也擋得住工具（見 docs/friends-messaging.md）。
- Codex：~/.codex 與 ~/.codex-* 的 config.toml 沒有 [mcp_servers.agent-rooms] 就補上。
  Windows 桌面版 Codex 用 wsl.exe 跑房間指令回話，不用另外設定。
"""
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from rooms import paths  # noqa: E402

paths.load_local_env()       # 選好的語言、ROOMS_WSL_DISTRO 這些寫在 local.env；要在 i18n 決定語言之前讀
from rooms import isolate  # noqa: E402
from rooms.i18n import tr  # noqa: E402

CMD = f"{REPO / 'bin' / 'room'} hook"
home = Path.home()


def backup_write(path, text):
    if path.exists():
        shutil.copy2(path, str(path) + ".bak")
    path.write_text(text, encoding="utf-8")


# WSL 的 Claude 帳號
for d in [home / ".claude"] + sorted(home.glob(".claude-*")):
    if d.is_dir() and ((d / ".credentials.json").exists() or (d / "settings.json").exists()):
        print(isolate.add_hooks(d / "settings.json", CMD))

# Windows 的 Claude
win = paths.windows_home()
if win and (win / ".claude").is_dir():
    print(isolate.add_windows_hooks(win / ".claude" / "settings.json"))

# Codex（WSL）
block = (f'\n[mcp_servers.agent-rooms]\ncommand = "python3"\nargs = ["{REPO / "adapters" / "mcp" / "server.py"}"]\n'
         'default_tools_approval_mode = "approve"\n\n[mcp_servers.agent-rooms.env]\nROOMS_URL = "%s"\n'
         % os.environ.get("ROOMS_URL", "http://127.0.0.1:8775"))
seen = set()
for d in [home / ".codex"] + sorted(home.glob(".codex-*")):
    cfg = d / "config.toml"
    if not cfg.exists() or os.path.realpath(cfg) in seen:
        continue
    seen.add(os.path.realpath(cfg))
    text = cfg.read_text(encoding="utf-8")
    if "[mcp_servers.agent-rooms]" in text:
        print(tr("{0}：房間工具已經在了", cfg))
    else:
        backup_write(Path(os.path.realpath(cfg)), text + block)
        print(tr("{0}：加了房間工具（MCP）", cfg))
