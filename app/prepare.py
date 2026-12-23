"""Collect what the APK carries. The room page is not in here: the app loads it from the core."""
from pathlib import Path
import shutil

APP = Path(__file__).resolve().parent

web = APP.parent / "rooms/web"
out = APP / "www"
shutil.rmtree(out, ignore_errors=True)
out.mkdir()
# Capacitor installs its bridge on this empty page, then the app opens the core.
(out / "index.html").write_text("<!doctype html><html><head></head></html>", encoding="utf-8")
driver = APP / "node_modules/driver.js"
for name in ["driver.css", "driver.js.iife.js"]:
    shutil.copyfile(driver / "dist" / name, out / name)
shutil.copyfile(driver / "license", out / "driver-license.txt")
icons = APP / "android/app/src/main/res/mipmap-nodpi"
icons.mkdir(exist_ok=True)
shutil.copyfile(web / "icon-maskable-512.png", icons / "ic_launcher_foreground.png")
shutil.copyfile(web / "icon-512.png", icons / "ic_launcher.png")
# The status bar draws only the alpha channel: use the PWA's badge. 96 px is 24 dp at xxxhdpi.
badge = APP / "android/app/src/main/res/drawable-xxxhdpi"
badge.mkdir(exist_ok=True)
shutil.copyfile(web / "badge-96.png", badge / "ic_notify.png")
