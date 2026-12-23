"""Test a fresh remote core. Read the user key from stdin, never follow redirects."""
import argparse
from contextlib import contextmanager
import hashlib
import http.client
import json
import re
import sys
from urllib.parse import urlsplit


def require(ok, reason):
    if not ok:
        raise SystemExit(reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("user")
    parser.add_argument("--exercise", action="store_true", help="create and archive a test room on an empty core")
    args = parser.parse_args()
    url = urlsplit(args.origin)
    require(url.hostname and not url.username and not url.password and url.path in ("", "/")
            and not url.query and not url.fragment, "Expected a root URL")
    require(url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1"),
            "HTTPS required except on loopback")
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    token = sys.stdin.read().strip()
    require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", token), "Expected one user key on stdin")

    @contextmanager
    def request(path, data=None, *, auth=True, status=200, headers=None):
        headers = dict(headers or {})
        if auth:
            headers["Authorization"] = "Bearer " + token
        if isinstance(data, dict):
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        conn = connection(url.hostname, url.port, timeout=30)
        try:
            conn.request("GET" if data is None else "POST", path, data, headers)
            response = conn.getresponse()
            require(response.status == status, f"HTTP {response.status}, expected {status}")
            with response:
                yield response
        finally:
            conn.close()

    def api(path, data=None):
        with request(path, data) as response:
            return json.load(response)["result"]

    with request("/", auth=False) as page:
        require(page.headers.get_content_type() == "text/html", "Missing room page")
    for path in ("/api/overview", "/api/events"):
        with request(path, auth=False, status=401):
            pass
    with request("/api/keys", status=403):
        pass
    require("supported" in api("/api/push"), "Android login check failed")
    overview = api("/api/overview")
    require(overview["user"]["id"] == args.user, "Wrong user")
    print("Anonymous overview/events 401, key management 403, Android login + overview 200:", args.user)
    if not args.exercise:
        return
    require(not overview["rooms"], "Exercise only on an empty core")
    with request("/api/events") as stream:
        require(stream.headers.get_content_type() == "text/event-stream", "Expected SSE")

        def update():
            require(stream.readline() == b"data: update\n" and stream.readline() == b"\n", "Missing SSE update")

        update()
        room = api("/api/rooms", {"name": "Cloud core test"})
        require(room["owner"] == args.user, "Wrong room owner")
        path = "/api/rooms/" + room["room_id"]
        try:
            update()
            print("SSE initial update + room creation update OK")
            data = bytes(range(256)) * 4096 + b"rooms"
            rel = api(path + "/upload_raw?name=probe.bin", data)["rel"]
            try:
                ticket = api("/api/files/ticket", {"rel": rel})["url"]
                with request(ticket, auth=False) as download:
                    require(download.read() == data, "Download mismatch")
                    etag = download.headers["ETag"]
                with request(ticket, auth=False, status=206,
                             headers={"Range": "bytes=70001-", "If-Range": etag}) as resume:
                    require(resume.read() == data[70001:], "Range mismatch")
                print("upload_raw + ticket download + Range 206 OK:", len(data), "bytes, SHA256", hashlib.sha256(data).hexdigest())
            finally:
                api("/api/files/delete", {"rel": rel})
        finally:
            api(path + "/delete", {})


if __name__ == "__main__":
    main()
