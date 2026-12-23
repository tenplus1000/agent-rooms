package io.github.agentrooms.mobile;

import java.io.InputStream;
import java.net.URL;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

/** GET /api/push requires a user key even when Web Push is disabled. */
final class CoreInfo {
    record Info(boolean english, boolean fcm) {}

    static Info read(String origin, String token) throws Exception {
        HttpsURLConnection conn = (HttpsURLConnection) new URL(origin + "/api/push").openConnection();
        conn.setConnectTimeout(10000);
        conn.setReadTimeout(10000);
        conn.setInstanceFollowRedirects(false);
        conn.setUseCaches(false);
        conn.setRequestProperty("Authorization", "Bearer " + token);
        try {
            int code = conn.getResponseCode();
            if (code == 401 || code == 403) throw new SecurityException();
            if (code != 200) throw new java.io.IOException();
            try (InputStream in = conn.getInputStream()) {
                byte[] data = new byte[262144];
                int n = 0, count;
                while (n < data.length && (count = in.read(data, n, data.length - n)) > 0) n += count;
                JSONObject obj = new JSONObject(new String(data, 0, n, "UTF-8"));
                JSONObject result = obj.getJSONObject("result");
                if (!obj.getBoolean("ok") || !result.has("supported")) throw new java.io.IOException();
                return new Info("en".equals(conn.getHeaderField("X-Rooms-Lang")), result.optBoolean("fcm"));
            }
        } finally {
            conn.disconnect();
        }
    }
}
