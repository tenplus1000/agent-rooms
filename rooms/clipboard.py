"""把一段文字放進這台電腦的剪貼簿（手機頁面的「傳到電腦」，由本機小幫手呼叫）。

文字一律從標準輸入交給系統的剪貼簿程式：放在指令列上，別的程式用 ps 就看得到。不寫檔、不印 log，錯誤訊息裡也沒有內容。
"""
import os
import shutil
import subprocess

from rooms import paths
from rooms.i18n import tr

POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
# 三個格式是 Windows 給密碼管理程式用的標記：不進剪貼簿歷程記錄（Win+V）、不同步到雲端
WINDOWS_SCRIPT = (
    "$ErrorActionPreference='Stop'; "
    "$t=(New-Object IO.StreamReader([Console]::OpenStandardInput(),(New-Object Text.UTF8Encoding $false))).ReadToEnd(); "
    "Add-Type -AssemblyName System.Windows.Forms; $d=New-Object Windows.Forms.DataObject; $d.SetText($t,'UnicodeText'); "
    "foreach($f in 'ExcludeClipboardContentFromMonitorProcessing','CanIncludeInClipboardHistory','CanUploadToCloudClipboard')"
    "{$d.SetData($f,$false,(New-Object IO.MemoryStream (,[byte[]](0,0,0,0))))}; "
    "[Windows.Forms.Clipboard]::SetDataObject($d,$true,10,100)")


def command():
    """這台電腦寫剪貼簿的指令；沒有可用的就回 None。"""
    system = paths.system()
    if system == "darwin":
        return ["/usr/bin/pbcopy"]
    if system in ("windows", "wsl"):
        # 用系統服務啟動時 PATH 裡沒有 Windows 的資料夾
        exe = shutil.which("powershell.exe") or (POWERSHELL if system == "wsl" else "powershell.exe")
        return [exe, "-NoProfile", "-NonInteractive", "-STA", "-Command", WINDOWS_SCRIPT]
    if os.environ.get("WAYLAND_DISPLAY"):
        exe = paths.find_bin("wl-copy")
        if exe:
            return [exe]
    if os.environ.get("DISPLAY"):
        for name, *args in (("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input")):
            exe = paths.find_bin(name)
            if exe:
                return [exe, *args]
    return None


def write(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError(tr("沒有內容可以傳"))
    cmd = command()
    if not cmd:
        return {"copied": False, "why": tr("這台電腦沒有可用的剪貼簿：Wayland 要裝 wl-clipboard，X11 要裝 xclip，"
                                           "而且小幫手要在桌面環境裡執行")}
    system, env, cwd = paths.system(), dict(os.environ), None
    if system == "darwin":
        env["LC_ALL"] = "en_US.UTF-8"           # 用 launchd 啟動時沒有語系，pbcopy 會把中文當成別的編碼
    elif system == "linux":
        # wl-copy 會先把內容放進暫存檔：指到登入期間才存在的記憶體資料夾，不落在磁碟上
        env["TMPDIR"] = env.get("XDG_RUNTIME_DIR") or "/dev/shm"
    else:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        cwd = os.path.dirname(cmd[0]) or None
    try:
        # xclip、wl-copy 會留在背景供人貼上：不接它們的輸出，不然會一直等到它們結束
        done = subprocess.run(cmd, input=text.encode("utf-8", "replace"), stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=20, env=env, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return {"copied": False, "why": tr("寫不進電腦的剪貼簿：{0} 沒有正常執行", os.path.basename(cmd[0]))}
    if done.returncode:
        return {"copied": False, "why": tr("寫不進電腦的剪貼簿：{0} 沒有正常執行", os.path.basename(cmd[0]))}
    return {"copied": True}
