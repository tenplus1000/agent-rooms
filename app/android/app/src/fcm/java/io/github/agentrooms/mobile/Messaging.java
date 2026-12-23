package io.github.agentrooms.mobile;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;
import com.google.android.gms.tasks.Tasks;
import com.google.firebase.messaging.FirebaseMessaging;
import com.google.firebase.messaging.FirebaseMessagingService;
import com.google.firebase.messaging.RemoteMessage;
import java.io.OutputStream;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;
import static java.nio.charset.StandardCharsets.UTF_8;

public final class Messaging extends FirebaseMessagingService {
    private static final ExecutorService worker = Executors.newSingleThreadExecutor();

    static boolean available() { return true; }

    @Override public void onMessageReceived(RemoteMessage message) {
        if (Alerts.fcm(this)) Alerts.show(this, message.getData());
    }

    @Override public void onNewToken(String token) {
        if (Alerts.fcm(this) && Alerts.enabled(this)) sync(this, true);
    }

    static void sync(Context context, boolean enabled) {
        Context app = context.getApplicationContext();
        CoreStore.Core core;
        try {
            core = new CoreStore(app).active();
            if (core == null) return;
        } catch (Exception error) { return; }
        worker.execute(() -> {
            try {
                String token = enabled ? Tasks.await(FirebaseMessaging.getInstance().getToken(), 20, TimeUnit.SECONDS) : "";
                HttpsURLConnection conn = (HttpsURLConnection) new URL(core.origin() + "/api/push/fcm").openConnection();
                try {
                    conn.setConnectTimeout(10000);
                    conn.setReadTimeout(10000);
                    conn.setInstanceFollowRedirects(false);
                    conn.setRequestMethod("POST");
                    conn.setDoOutput(true);
                    conn.setRequestProperty("Authorization", "Bearer " + core.token());
                    conn.setRequestProperty("Content-Type", "application/json");
                    try (OutputStream out = conn.getOutputStream()) {
                        out.write(new JSONObject().put("token", token).put("device", core.id())
                            .put("text", Alerts.text(app)).toString().getBytes(UTF_8));
                    }
                    if (conn.getResponseCode() != 200) throw new java.io.IOException();
                } finally {
                    conn.disconnect();
                }
            } catch (Exception error) {
                new Handler(Looper.getMainLooper()).post(() -> Toast.makeText(app, Lang.wrap(app).getString(R.string.failed), Toast.LENGTH_LONG).show());
            }
        });
    }
}
