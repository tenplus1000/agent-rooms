"""跨系統測試的工具：每個跟系統有關的函式都要有 macOS、WSL、Linux 的測試（tests/test_platforms.py 會檢查）。

  from tests.platforms import covers, simulate

  @covers("rooms.local.folder_command", os="darwin")
  def test_finder(self):
      with simulate("darwin"):
          ...
os 可以是一個或一組（"darwin"、"wsl"、"linux"）。covers 只是標記，不改測試本身。
"""
import sys
from contextlib import contextmanager
from unittest import mock

OSES = ("darwin", "wsl", "linux")


def covers(*names, os):
    def wrap(test):
        return test
    return wrap


@contextmanager
def simulate(os_name):
    """假裝跑在某個系統上：paths.system()、procs.LINUX（有沒有 /proc）、sys.platform 一起換。"""
    from rooms import paths, procs
    assert os_name in OSES
    with mock.patch.object(paths, "system", lambda: os_name), \
            mock.patch.object(procs, "LINUX", os_name != "darwin"), \
            mock.patch.object(sys, "platform", "darwin" if os_name == "darwin" else "linux"):
        yield
