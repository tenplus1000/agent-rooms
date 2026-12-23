// Called at document start on the configured HTTPS origin, before the UI runs.
((token, version, coreName) => {
  if (window !== top || location.pathname !== "/") return;
  const send = window.fetch.bind(window);
  const marker = "agent-rooms-android";
  window.roomsAndroid = { marker, version, coreName };
  window.fetch = (input, init = {}) => {
    const headers = new Headers(init.headers);
    if (headers.get("Authorization") !== "Bearer " + marker) return send(input, init);
    const url = new URL(input, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/"))
      return Promise.reject(new TypeError("Invalid core request"));
    headers.set("Authorization", "Bearer " + token);
    return send(url.href, { ...init, headers, redirect: "error", cache: "no-store" });
  };
})
