"""邀請人那台：一套已經設好中繼的測試核心，加上有 HTTPS 的測試中繼；另外一套什麼都沒設的核心，是陌生人再邀的人（聽 8785）。跑在自己的容器，用同一份公開版內容。

  python inviter.py <公開版資料夾> <中繼網域>     （核心聽 8775，中繼聽 443）
憑證是臨時自簽的；check.py 另外把它加進陌生人核心的信任清單（正式的中繼用公開憑證，不用這一步）。
"""
import json
import os
import ssl
import subprocess
import sys
import threading
from pathlib import Path

root, domain = sys.argv[1:]
sys.path.insert(0, root)
os.environ.update(ROOMS_JUDGE="off", ROOMS_LANG="zh", ROOMS_USER_ID="ann")
from rooms import server  # noqa: E402
from rooms.friends import relay  # noqa: E402

data = Path("/inviter")
friends = data / "friends"
friends.mkdir(parents=True)
subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                "-keyout", data / "key.pem", "-out", data / "cert.pem", "-subj", "/CN=stranger test relay",
                "-addext", f"subjectAltName=DNS:{domain}"], check=True, capture_output=True)
owner = relay.token()
(friends / "owner.key").write_text(owner)
(friends / "config.json").write_text(json.dumps(dict(name="安安", origin=f"https://{domain}")))
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(data / "cert.pem", data / "key.pem")
relay.HOST = "0.0.0.0"
queue = relay.server(relay.Queue(data / "relay.db"), port=443, registration=owner)
queue.socket = context.wrap_socket(queue.socket, server_side=True)
threading.Thread(target=queue.serve_forever, daemon=True).start()
relay.HOST = "127.0.0.1"
# 邀請人的核心在同一台，也走同一個 HTTPS 網址
os.environ["SSL_CERT_FILE"] = str(data / "cert.pem")
subprocess.Popen([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from rooms import server; server.serve('/third', '0.0.0.0', 8785)", root],
                 env=dict(os.environ, ROOMS_USER_ID="ho", ROOMS_USER_NAME="小何"))
server.serve(str(data), "0.0.0.0", 8775)
