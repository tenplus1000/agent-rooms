# WSL 看門狗：WSL 卡死（指令叫不回來）時自動 wsl --shutdown 再開起來。
#
# 為什麼要：WSL 裡有程式吃光記憶體時，常常不是只砍掉那支程式，而是整個 WSL 卡住；
# 接到 WSL 的東西（Windows 桌面版 Claude 的 hook、房間核心、轉送程式）全部跟著停，只能手動重開。
#
# 怎麼判斷卡死：每隔 Interval 秒叫 WSL 跑一個什麼都不做的指令（true），Timeout 秒內沒回來算一次；
# 連續 Strikes 次才重開（WSL 只是忙、慢一下不會被誤殺）。WSL 本來就沒開著就不管（使用者自己關的）。
# 重開後 systemd 會把 enable 的服務（含 linger 的使用者服務、docker）自己帶起來。
#
# 安裝：這個檔要複製到 Windows 自己的磁碟（WSL 卡住時 \\wsl$ 底下的檔也讀不到），再設成登入時在背景跑：
#   schtasks /Create /TN "WSL Watchdog" /SC ONLOGON /RL LIMITED /F /TR "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File <這個檔的路徑>"
# 紀錄：%LOCALAPPDATA%\wsl-watchdog\log.txt
# 測試（不會真的重開）：加 -DryRun；-Probe 可以換成會卡住的指令，例如 "sleep 60"
param(
    [string]$Distro = "Ubuntu",
    [int]$Interval = 60,
    [int]$Timeout = 25,
    [int]$Strikes = 3,
    [int]$Cooldown = 300,
    [string]$Probe = "true",
    [switch]$DryRun,
    [int]$RunFor = 0          # 測試用：跑幾秒就結束（0＝一直跑）
)

$dir = Join-Path $env:LOCALAPPDATA "wsl-watchdog"
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$logFile = Join-Path $dir "log.txt"
function Log($text) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $text
    Add-Content -Path $logFile -Value $line -Encoding UTF8
}

# 同時只跑一個
$mutex = New-Object System.Threading.Mutex($false, "Local\WslWatchdog")
if (-not $mutex.WaitOne(0)) { exit 0 }

# 跑一個 wsl.exe 指令，最多等 $wait 秒；回 $null 表示沒回來（已經砍掉那個 wsl.exe）
function Run-Wsl([string[]]$argv, [int]$wait) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "wsl.exe"
    $psi.Arguments = ($argv -join " ")
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::Unicode
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEndAsync()
    try {
        if (-not $p.WaitForExit($wait * 1000)) {
            try { $p.Kill() } catch {}
            return $null
        }
        return @{ code = $p.ExitCode; out = $out.Result }
    } finally { $p.Dispose() }        # 每分鐘開兩個，不釋放的話幾週下來 handle 會越堆越多
}

function Notify($text) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $icon = New-Object System.Windows.Forms.NotifyIcon
        $icon.Icon = [System.Drawing.SystemIcons]::Warning
        $icon.Visible = $true
        $icon.ShowBalloonTip(15000, "WSL 看門狗", $text, [System.Windows.Forms.ToolTipIcon]::Warning)
        Start-Sleep -Seconds 16
        $icon.Dispose()
    } catch {}
}

Log ("啟動：{0}，每 {1} 秒查一次，{2} 秒沒回算一次，連續 {3} 次重開{4}" -f $Distro, $Interval, $Timeout, $Strikes, $(if ($DryRun) { "（試跑，不會真的重開）" } else { "" }))
$start = Get-Date
$fails = 0
while ($true) {
    if ($RunFor -gt 0 -and ((Get-Date) - $start).TotalSeconds -ge $RunFor) { Log "試跑時間到，結束"; break }
    $running = Run-Wsl @("--list", "--running", "--quiet") $Timeout
    if ($null -eq $running) {
        $ok = $false; $why = "列出執行中的 WSL 沒回來"
    } elseif (-not ($running.out -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ -eq $Distro })) {
        $fails = 0; Start-Sleep -Seconds $Interval; continue        # 沒開著：使用者自己關的，不管
    } else {
        $r = Run-Wsl @("-d", $Distro, "-e", "sh", "-c", "`"$Probe`"") $Timeout
        $ok = ($null -ne $r); $why = "$Timeout 秒內沒回應"
    }
    if ($ok) {
        if ($fails -gt 0) { Log "恢復回應（之前連續 $fails 次沒回）" }
        $fails = 0
    } else {
        $fails++
        Log "沒回應 $fails/$Strikes：$why"
        if ($fails -ge $Strikes) {
            if ($DryRun) {
                Log "試跑：這裡會 wsl --shutdown 再開起來"
            } else {
                Log "卡死，wsl --shutdown"
                $down = Run-Wsl @("--shutdown") 120
                Log $(if ($null -eq $down) { "wsl --shutdown 兩分鐘沒結束" } else { "已關閉" })
                Start-Sleep -Seconds 5
                $up = Run-Wsl @("-d", $Distro, "-e", "true") 180
                Log $(if ($null -eq $up) { "重新啟動三分鐘沒回應" } else { "已重新啟動" })
                Notify "WSL 卡死，已自動重開（紀錄在 $logFile）"
            }
            $fails = 0
            if (-not $DryRun) { Start-Sleep -Seconds $Cooldown }      # 剛重開，給它時間把服務帶起來
            continue
        }
    }
    Start-Sleep -Seconds $Interval
}
