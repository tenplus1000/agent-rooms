"""使用者（房間工具的主人）是誰：不寫死，由設定決定。

  ROOMS_USER_ID     房裡 @ 使用者的寫法、資料裡的身分，例如 alex；預設 user
  ROOMS_USER_NAME   顯示的名字，例如 Alex；預設跟 ROOMS_USER_ID 一樣
  ROOMS_OWNER_LABEL 房間負責人的叫法（給 agent 的規則、畫面上的 ★），例如「主持」「lead」；預設「負責人」（英文介面是 lead）
  ROOMS_TZ          命令列與給 agent 的時間用哪個時區（IANA 名稱，例如 Europe/Berlin）；預設跟系統一樣。
                    資料裡一律存 UTC；網頁照瀏覽器所在的時區顯示。

改了 ROOMS_USER_ID 之後，舊資料裡用舊 id 記下的發言和負責人就對不上了，所以第一次設定好就不要再改。
命令列和轉送程式從 repo 根目錄的 local.env 讀（bin/ 的包裝，或 paths.load_local_env），核心的 container 由 compose 帶進來。
"""

import datetime
import os

from rooms import i18n
from rooms.i18n import tr

USER = (os.environ.get("ROOMS_USER_ID", "").strip() or "user").lower()
USER_NAME = os.environ.get("ROOMS_USER_NAME", "").strip() or USER
OWNER_LABEL = os.environ.get("ROOMS_OWNER_LABEL", "").strip() or "負責人"


def owner_label():
    """負責人的叫法，照目前語言：自訂的是中文叫法（例如「主持」）時，英文介面用 lead。"""
    return tr("負責人") if i18n.lang() == "en" and i18n.CJK.search(OWNER_LABEL) else OWNER_LABEL


# 轉送程式替關掉的 Claude 視窗重開時送的第一句開頭：hook 看到它就知道不是使用者開口
REOPEN_MARK = "【房間叫醒】"
REOPEN_MARKS = i18n.both(REOPEN_MARK)      # 換過語言：紀錄和開著的視窗裡兩種都有


def relay_marks():
    """對話紀錄裡「使用者」那一欄其實不是使用者開口的，認得出來的寫法：(開頭是這些的, 裡面任何地方有這些的)。
    別的 agent 用 cross-session 轉來的，和它的送達通知；子代理交回來的報告；房間叫醒送進去的（開頭標 REOPEN_MARK，加上標記之前記進去的 Codex 送達，開頭是房間規則）。"""
    return (("<cross-session-message", "<agent-message", "[Cross-session delivery notice]", *REOPEN_MARKS, *i18n.both("你現在在 {0} 的房間工具裡", USER_NAME)),
            i18n.both("\n房間的新訊息：\n"))


def squash(text):
    """比對原話用：空白、換行都不計，其他一字不差。"""
    return "".join(str(text or "").split())


def in_user_zone(moment):
    """換成使用者所在時區（ROOMS_TZ，沒設或寫錯就用系統時區）；沒帶時區的當成就是那個時區的時間。"""
    zone = os.environ.get("ROOMS_TZ", "").strip()
    if zone:
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(zone)
            return moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
        except Exception:
            pass
    return moment.astimezone()


def local_time(iso, fmt="%m-%d %H:%M"):
    """資料裡的 UTC 時間 → 使用者所在時區（ROOMS_TZ，沒設就用系統時區）。冬令、夏令照時區規則自己換。"""
    try:
        moment = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return in_user_zone(moment.astimezone()).strftime(fmt)
