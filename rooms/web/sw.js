// 房間 App 的 service worker：只快取畫面殼（網頁本身、圖示、manifest），讓「加到主畫面」的 App 離線也打得開；
// /api/ 一律直接走網路、不經手，有鑰匙的請求和回應都不會進快取。另外接 Web Push：顯示通知、點了打開那間房。
// BUILD 由核心送出 sw.js 時換成畫面檔（index.html、圖示等）的雜湊：畫面一改，sw.js 的內容就變，
// 瀏覽器偵測到新版，頁面才有辦法提示「有新版本」。
const BUILD = "__BUILD__";
const SHELL = "rooms-shell-" + BUILD;
const FILES = ["./", "manifest.webmanifest", "favicon.svg", "apple-touch-icon.png", "icon-192.png", "icon-512.png",
  "icon-maskable-512.png", "badge-96.png"];
const SHELL_URLS = new Set(FILES.map(f => new URL(f, self.registration.scope).href));
const INDEX = new URL("./", self.registration.scope).href;

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(FILES)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== SHELL).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

// 殼：先走網路（核心更新了畫面就拿新的），連不上才用快取。index.html 帶查詢字串（?room=）也算同一份。
// 中間的轉送回 502／503／504（tailscale serve 在核心重啟時回 502）也算連不上：拿快取的畫面出來，頁面自己出斷線提示、重連。
const GATEWAY_ERRORS = [502, 503, 504];
self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || req.headers.has("Authorization")) return;
  const bare = url.origin + url.pathname;
  const isPage = req.mode === "navigate" && (bare === INDEX || bare === INDEX + "index.html");
  if (!isPage && !SHELL_URLS.has(bare)) return;          // /api/ 和其他一切：瀏覽器自己處理
  const key = isPage ? INDEX : bare;
  e.respondWith(fetch(req).then(async resp => {
    if (GATEWAY_ERRORS.includes(resp.status)) return (await caches.match(key)) || resp;    // 沒快取過就照給轉送的錯誤頁
    if (resp.ok && resp.type === "basic") {
      const copy = resp.clone();
      caches.open(SHELL).then(c => c.put(key, copy));
    }
    return resp;
  }).catch(() => caches.match(key).then(hit => hit || Response.error())));
});

// 這台裝置上有沒有一頁正開著這間房在看。頁面剛打開對話、忙著畫的時候會晚回答；
// 三秒內沒回答（舊版頁面、卡住）就當成沒有，照常通知。
const ANSWER_MS = 3000;
async function viewing(room) {
  if (!room) return false;
  const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const asked = wins.filter(w => w.visibilityState === "visible").map(w => new Promise(done => {
    const line = new MessageChannel();
    line.port1.onmessage = e => done(e.data === true);
    setTimeout(done, ANSWER_MS, false);
    w.postMessage({ type: "viewing", room }, [line.port2]);
  }));
  return (await Promise.all(asked)).includes(true);
}
// Safari（iPhone 全部的瀏覽器）收到推播沒顯示通知，三次就撤銷訂閱，所以那邊先顯示、正在看再收掉。
// Chromium 只要網站有看得到的分頁就准許不顯示。
const MUST_SHOW = /AppleWebKit/.test(navigator.userAgent) && !/Chrom(e|ium)\//.test(navigator.userAgent);

// 推播：核心送來的只有「誰在哪間房找你」；這台自己開了才多一小段內容。
self.addEventListener("push", e => {
  let m = {};
  try { m = e.data ? e.data.json() : {}; } catch { m = {}; }
  const title = m.title || "房間";
  const tag = m.tag || m.room || "rooms";
  const show = () => self.registration.showNotification(title, {
    body: m.text || m.body || "有人找你",       // text：這台開了「通知顯示訊息內容」才有
    tag,
    renotify: true,
    icon: "icon-192.png",
    badge: "badge-96.png",           // 安卓狀態列的小圖示：只看透明度，要單色剪影，不然會變白方塊
    data: { room: m.room || "", url: m.url || "./" },
  });
  e.waitUntil((async () => {
    if (!MUST_SHOW) return (await viewing(m.room)) || show();
    await show();
    if (await viewing(m.room)) for (const n of await self.registration.getNotifications({ tag })) n.close();
  })());
});

// 點通知：已經開著的房間畫面就叫它切到那間房，沒開就開一個新的。
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const { room, url } = e.notification.data || {};
  const target = new URL(url || "./", self.registration.scope).href;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const mine = wins.find(w => new URL(w.url).origin === self.location.origin);
    if (mine) {
      if (room) mine.postMessage({ type: "open-room", room });
      return mine.focus();
    }
    return self.clients.openWindow(target);
  })());
});

// 瀏覽器自己換掉訂閱（金鑰輪替等）時，用同一把公鑰重訂；送回核心要鑰匙，交給開著的頁面去送。
self.addEventListener("pushsubscriptionchange", e => {
  e.waitUntil((async () => {
    const old = e.oldSubscription;
    const key = old && old.options && old.options.applicationServerKey;
    if (!key) return;
    const sub = await self.registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) w.postMessage({ type: "push-renew", subscription: sub.toJSON(), old: old.endpoint });
  })());
});
