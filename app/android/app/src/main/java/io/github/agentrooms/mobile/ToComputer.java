package io.github.agentrooms.mobile;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.util.List;
import java.util.Map;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

import static java.nio.charset.StandardCharsets.UTF_8;

/**
 * Puts text into the computer's clipboard: what this phone copied (the button on the status notification) or what
 * another app shares. Android lets only the focused app read the clipboard, so this is an invisible activity that
 * takes focus, reads once and closes. Other apps reach it only through the exported share alias, which never reads
 * the clipboard.
 */
public final class ToComputer extends Activity {
    private static final int LIMIT = 65536;      // rooms/tool_proxy.py
    private boolean done;

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (!focused || done) return;
        done = true;
        Intent intent = getIntent();
        boolean alias = !getClass().getName().equals(getComponentName().getClassName());
        String id = new CoreStore(this).activeId();
        if (!alias && (id == null || !id.equals(intent.getAction()))) {
            finish();
            return;
        }
        CharSequence text = alias ? intent.getCharSequenceExtra(Intent.EXTRA_TEXT) : copied();
        send(getApplicationContext(), id, text == null ? "" : text.toString());
        finish();
    }

    private CharSequence copied() {
        ClipData clip = getSystemService(ClipboardManager.class).getPrimaryClip();
        return clip == null || clip.getItemCount() == 0 ? null : clip.getItemAt(0).getText();
    }

    private static void send(Context app, String id, String text) {
        if (text.trim().isEmpty()) {
            say(app, Lang.wrap(app).getString(R.string.nothing_copied));
            return;
        }
        new Thread(() -> {
            String result;
            try {
                CoreStore.Core core = new CoreStore(app).active();
                if (core == null || !core.id().equals(id)) result = Lang.wrap(app).getString(R.string.not_connected);
                else {
                    byte[] body = new JSONObject().put("text", text).toString().getBytes(UTF_8);
                    if (body.length > LIMIT) result = Lang.wrap(app).getString(R.string.too_long);
                    else {
                        JSONObject answer = put(core, body);
                        result = answer.optBoolean("copied") ? Lang.wrap(app).getString(R.string.sent)
                            : answer.optString("why", Lang.wrap(app).getString(R.string.not_sent));
                    }
                }
            } catch (Exception error) {      // never logged: the request holds the key and the text
                result = Lang.wrap(app).getString(R.string.not_sent);
            }
            say(app, result);
        }, "to-computer").start();
    }

    private static void say(Context app, String message) {
        new Handler(Looper.getMainLooper()).post(() -> Toast.makeText(app, message, Toast.LENGTH_LONG).show());
    }

    /** The same way as the page: a one-time ticket from the core, then the computer's helper. The core never sees the text. */
    private static JSONObject put(CoreStore.Core core, byte[] body) throws Exception {
        String[] cookie = new String[1];
        JSONObject grant = new JSONObject(post(core.origin() + "/api/tools/ticket", Map.of(
            "Origin", core.origin(), "Authorization", "Bearer " + core.token(), "Content-Type", "application/json"),
            "{\"id\":\"K0\"}".getBytes(UTF_8), null)).getJSONObject("result");
        URL home = new URL(core.origin());
        String helper = new URL("https", home.getHost(), grant.getInt("port"), "").toString();
        post(helper + "/.rooms-ticket", Map.of("Origin", core.origin(), "Content-Type", "text/plain"),
            grant.getString("ticket").getBytes(UTF_8), cookie);
        if (cookie[0] == null) throw new IOException();
        return new JSONObject(post(helper + "/local/clipboard", Map.of("Origin", core.origin(), "X-Rooms-Local", "1",
            "Cookie", cookie[0], "Content-Type", "application/json"), body, null));
    }

    private static String post(String url, Map<String, String> headers, byte[] body, String[] cookie) throws IOException {
        HttpsURLConnection conn = (HttpsURLConnection) new URL(url).openConnection();
        try {
            conn.setConnectTimeout(10000);
            conn.setReadTimeout(30000);          // starting PowerShell takes a few seconds on a busy computer
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            conn.setRequestMethod("POST");
            conn.setDoOutput(true);
            headers.forEach(conn::setRequestProperty);
            try (OutputStream out = conn.getOutputStream()) { out.write(body); }
            int code = conn.getResponseCode();
            if (code != 200 && code != 204) throw new IOException();
            if (cookie != null) {
                List<String> set = conn.getHeaderFields().get("Set-Cookie");
                if (set != null && !set.isEmpty()) cookie[0] = set.get(0).split(";", 2)[0];
            }
            ByteArrayOutputStream text = new ByteArrayOutputStream();
            if (code == 200) try (InputStream in = conn.getInputStream()) {
                byte[] part = new byte[4096];
                for (int n; (n = in.read(part)) > 0 && text.size() < LIMIT; ) text.write(part, 0, n);
            }
            return text.toString("UTF-8");
        } finally {
            conn.disconnect();
        }
    }
}
