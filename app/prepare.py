"""Generate the same HTML as the core, in both supported languages."""
from pathlib import Path
import shutil
import sys

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP.parent))
from rooms import i18n

web = APP.parent / "rooms/web"
out = APP / "www"
out.mkdir(exist_ok=True)
for lang, name in [("zh", "index.html"), ("en", "en.html")]:
    (out / name).write_bytes(i18n.page(web / "index.html", lang))
for name in ["favicon.svg", "apple-touch-icon.png"]:
    shutil.copyfile(web / name, out / name)
driver = APP / "node_modules/driver.js"
for name in ["driver.css", "driver.js.iife.js"]:
    shutil.copyfile(driver / "dist" / name, out / name)
shutil.copyfile(driver / "license", out / "driver-license.txt")
# Let Capacitor install its bridge before the first room document loads.
(out / "boot.html").write_text("<!doctype html><html><head></head></html>", encoding="utf-8")
icons = APP / "android/app/src/main/res/mipmap-nodpi"
icons.mkdir(exist_ok=True)
shutil.copyfile(web / "icon-maskable-512.png", icons / "ic_launcher_foreground.png")
shutil.copyfile(web / "icon-512.png", icons / "ic_launcher.png")
