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

test("PWA shortcuts read only names and HTTPS roots, never the key for this origin", () => {
  const html = readFileSync(new URL("../rooms/web/index.html", import.meta.url), "utf8");
  const source = html.slice(html.indexOf("function coreOrigin("), html.indexOf("function openCores("));
  const location = new URL("https://laptop.example.org/");
  const store = {get(key) {
    assert.equal(key, "cores");
    return [
      {url: location.origin, name: "Laptop"},
      {url: "https://Cloud.example.org:443/", name: "Cloud", token: "fake"},
      {url: "https://cloud.example.org/?key=fake", name: "Bad"},
      {url: "javascript:alert(1)", name: "Bad"},
      {url: "http://bad.example.org", name: "Bad"},
      {url: "https://user:pass@bad.example.org", name: "Bad"},
      {url: "https://bad.example.org/#fake", name: "Bad"},
      {url: "https://bad.example.org/path", name: "Bad"},
      null,
    ];
  }};
  const links = vm.runInNewContext(source + "coreLinks()", {store, location, URL, Map});
  assert.deepEqual([...links], [[location.origin, "Laptop"], ["https://cloud.example.org", "Cloud"]]);
});
