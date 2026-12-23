// node --test tests/android_auth.mjs
import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";

const auth = readFileSync(new URL("../app/android/app/src/main/assets/auth.js", import.meta.url), "utf8");
function start(main = true) {
  const window = { fetch: (url, options) => ({url, options}) };
  const location = new URL("https://rooms.example.org:444/");
  vm.runInNewContext(auth + '("test-key",3);', {window, location, URL, Headers, top: main ? window : {}});
  return window;
}

test("the token stays on the configured API, including uploads and SSE", async () => {
  const win = start();
  const headers = { Authorization: "Bearer " + win.roomsAndroid.marker };
  for (const path of ["/api/events", "/api/overview", "/api/rooms/R1/upload_raw?name=1"]) {
    const body = new Blob(["data"]);
    const {options, url} = win.fetch(path, {headers, body});
    assert.equal(options.headers.get("Authorization"), "Bearer test-key");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.body, body);
    assert.equal(url, "https://rooms.example.org:444" + path);
  }
  for (const path of ["/", "/api/../other", "//other.dev/api/x", "https://rooms.example.org/api/x",
                      "http://rooms.example.org:444/api/x", "https://rooms.example.org:18900/api/x"]) {
    await assert.rejects(win.fetch(path, {headers}), /Invalid core/);
  }
  assert.equal(win.fetch("https://tools.example.org/").options.headers, undefined);
  assert.equal(start(false).roomsAndroid, undefined);
  assert.equal(win.roomsAndroid.version, 3);
});
