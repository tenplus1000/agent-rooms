"""Optional Android delivery. Keep registrations separate from Web Push and from room history."""
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote


def configured(folder):
    path = os.environ.get("ROOMS_FCM_SERVICE_ACCOUNT", "").strip()
    if not path:
        return None
    try:
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        credentials = Credentials.from_service_account_file(
            path, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
        if not credentials.project_id:
            raise ValueError()
        return Pusher(folder, credentials.project_id, AuthorizedSession(credentials))
    except Exception as error:
        print("FCM disabled:", type(error).__name__, file=sys.stderr)
        return None


class Pusher:
    def __init__(self, folder, project, session):
        self.path = Path(folder) / "fcm.json"
        self.url = f"https://fcm.googleapis.com/v1/projects/{quote(project, safe='')}/messages:send"
        self.session = session
        self.lock = threading.Lock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fcm")
        try:
            self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.rows, dict) or not all(
                isinstance(row, dict) and "token" in row and "key" in row for row in self.rows.values()
            ):
                raise ValueError()
        except FileNotFoundError:
            self.rows = {}

    def _save(self, rows):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(rows, out)
        os.replace(tmp, self.path)
        self.rows = rows

    def register(self, device, token, key, text=False):
        with self.lock:
            rows = {d: row for d, row in self.rows.items() if d != device and row["token"] != token}
            if token:
                rows[device] = {"token": token, "key": key, **({"text": True} if text else {})}
            if len(rows) > 32:
                del rows[next(iter(rows))]
            if rows != self.rows:
                self._save(rows)

    def notify(self, message, keys):
        with self.lock:
            targets = list(self.rows.items())
        # Validate again at delivery time, including queued messages after a key was revoked.
        if targets:
            self.worker.submit(self._send, targets, message, keys)

    def _send(self, targets, message, keys):
        for device, row in targets:
            try:
                with self.lock:
                    if self.rows.get(device) != row:
                        continue
                    if row["key"] not in keys:
                        self._save({d: r for d, r in self.rows.items() if d != device})
                        continue
                # Data-only: Android chooses the channel on this phone, even in the background.
                data = {k: message[k] for k in ("title", "body", "room", "kind", "tag")}
                if row.get("text") and message.get("text"):
                    data["text"] = message["text"]
                data["device"] = device
                payload = {"token": row["token"], "data": data, "android": {"priority": "high", "ttl": "3600s"}}
                response = self.session.post(self.url, json={"message": payload}, timeout=10, allow_redirects=False)
                if response.ok:
                    continue
                details = response.json().get("error", {}).get("details", [])
                if any(d.get("errorCode") == "UNREGISTERED" for d in details):
                    with self.lock:
                        if self.rows.get(device) == row:
                            self._save({d: r for d, r in self.rows.items() if d != device})
                else:
                    print("FCM HTTP", response.status_code, file=sys.stderr)
            except Exception as error:
                print("FCM delivery failed:", type(error).__name__, file=sys.stderr)
