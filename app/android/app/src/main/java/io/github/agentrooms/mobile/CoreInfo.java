package io.github.agentrooms.mobile;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.URL;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLException;
import org.json.JSONException;
import org.json.JSONObject;

/** Reads the core over verified HTTPS and says what is wrong when it cannot. Redirects are never followed. */
final class CoreInfo {
    /** The oldest core interface this app works with. The core sends its own in X-Rooms-Api (rooms/server.py). */
    static final int API = 1;
    private static final int TIMEOUT = 15000, LIMIT = 16 << 20;

    enum Problem {
        UNREACHABLE(R.string.unreachable_title, R.string.unreachable),
        CERTIFICATE(R.string.certificate_title, R.string.certificate),
        STOPPED(R.string.stopped_title, R.string.stopped),
        NOT_CORE(R.string.not_core_title, R.string.not_core),
        OLD(R.string.old_title, R.string.old),
        DENIED(R.string.denied_title, R.string.denied);

        final int title, text;
        Problem(int title, int text) { this.title = title; this.text = text; }
    }

    static final class Failure extends IOException {
        final Problem problem;
        Failure(Problem problem) { super(problem.name()); this.problem = problem; }
    }

    record Info(boolean english, boolean fcm) {}
    record Page(byte[] html, String policy, boolean english) {}

    /** Every core answer carries its language and, since the app loads its page from the core, its interface version. */
    static Problem problem(int code, String lang, String api) {
        if (lang == null) return code == 502 || code == 503 || code == 504 ? Problem.STOPPED : Problem.NOT_CORE;
        if (api == null || !api.matches("[0-9]{1,6}") || Integer.parseInt(api) < API) return Problem.OLD;
        if (code == 401 || code == 403) return Problem.DENIED;
        return code == 200 ? null : Problem.STOPPED;
    }

    static Problem problem(Exception error) {
        if (error instanceof Failure failure) return failure.problem;
        if (error instanceof SSLException) return Problem.CERTIFICATE;
        return error instanceof JSONException ? Problem.NOT_CORE : Problem.UNREACHABLE;
    }

    private static boolean english(HttpsURLConnection conn) {
        return "en".equals(conn.getHeaderField("X-Rooms-Lang"));
    }

    private static HttpsURLConnection open(String url) throws IOException {
        HttpsURLConnection conn = (HttpsURLConnection) new URL(url).openConnection();
        conn.setConnectTimeout(TIMEOUT);
        conn.setReadTimeout(TIMEOUT);
        conn.setInstanceFollowRedirects(false);
        conn.setUseCaches(false);
        return conn;
    }

    /** The whole answer, so that a connection lost halfway counts as a failure and not as a broken page. */
    private static byte[] body(HttpsURLConnection conn) throws IOException {
        Problem problem = problem(conn.getResponseCode(), conn.getHeaderField("X-Rooms-Lang"), conn.getHeaderField("X-Rooms-Api"));
        if (problem != null) throw new Failure(problem);
        try (InputStream in = conn.getInputStream()) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] part = new byte[65536];
            for (int n; (n = in.read(part)) > 0; ) {
                out.write(part, 0, n);
                if (out.size() > LIMIT) throw new Failure(Problem.NOT_CORE);
            }
            return out.toByteArray();
        }
    }

    /** GET /api/push requires a user key even when Web Push is disabled. */
    static Info read(String origin, String token) throws Exception {
        HttpsURLConnection conn = open(origin + "/api/push");
        conn.setRequestProperty("Authorization", "Bearer " + token);
        try {
            JSONObject obj = new JSONObject(new String(body(conn), "UTF-8"));
            JSONObject result = obj.getJSONObject("result");
            if (!obj.getBoolean("ok") || !result.has("supported")) throw new Failure(Problem.NOT_CORE);
            return new Info(english(conn), result.optBoolean("fcm"));
        } finally {
            conn.disconnect();
        }
    }

    /** The room page is public, so this request carries no key. */
    static Page page(String origin) throws IOException {
        HttpsURLConnection conn = open(origin + "/");
        try {
            byte[] html = body(conn);
            String type = conn.getContentType();
            if (type == null || !type.startsWith("text/html")) throw new Failure(Problem.NOT_CORE);
            return new Page(html, conn.getHeaderField("Content-Security-Policy"), english(conn));
        } finally {
            conn.disconnect();
        }
    }
}
