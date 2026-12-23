package io.github.agentrooms.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.os.IBinder;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.URL;
import java.util.HashMap;
import java.util.Map;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

import static java.nio.charset.StandardCharsets.UTF_8;

/** A user-started messaging connection. Reconnect only while the user wants notifications. */
public final class NotificationService extends Service {
    private static final String STATUS = "rooms.connection";
    private static final int ID = 117;
    private volatile Thread reader;
    private volatile HttpsURLConnection active;
    private int minutes;

    @Override public IBinder onBind(Intent intent) { return null; }

    private Notification status(int text) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
            PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, STATUS)
            .setSmallIcon(R.drawable.ic_notify).setContentTitle(getString(R.string.app_name))
            .setContentText(getString(text)).setOnlyAlertOnce(true)
            .setContentIntent(open).setCategory(Notification.CATEGORY_SERVICE).build();
    }

    private void update(int text) {
        if (Thread.currentThread() == reader) getSystemService(NotificationManager.class).notify(ID, status(text));
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (!Alerts.enabled(this) || Alerts.fcm(this)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        int interval = Alerts.prefs(this).getInt("minutes", 2);
        if (reader != null && minutes == interval) return START_STICKY;
        stopReading();
        minutes = interval;
        getSystemService(NotificationManager.class).createNotificationChannel(
            new NotificationChannel(STATUS, getString(R.string.live), NotificationManager.IMPORTANCE_MIN));
        startForeground(ID, status(R.string.reconnecting));
        reader = new Thread(() -> listen(interval), "rooms-notifications");
        reader.start();
        return START_STICKY;
    }

    private void stopReading() {
        Thread previous = reader;
        reader = null;
        if (previous != null) previous.interrupt();
        HttpsURLConnection conn = active;
        active = null;
        if (conn != null) new Thread(conn::disconnect, "close-notifications").start();
    }

    @Override public void onDestroy() {
        stopReading();
        super.onDestroy();
    }

    private boolean running() {
        return reader == Thread.currentThread() && !Thread.currentThread().isInterrupted();
    }

    private void listen(int interval) {
        int delay = 2;
        String cursor = "";
        while (running() && Alerts.enabled(this) && !Alerts.fcm(this)) {
            HttpsURLConnection conn = null;
            try {
                CoreStore.Core core = new CoreStore(this).active();
                if (core == null) break;
                conn = (HttpsURLConnection) new URL(core.origin() + "/api/notifications?heartbeat=" + interval).openConnection();
                if (!running()) return;
                active = conn;
                conn.setConnectTimeout(15000);
                conn.setReadTimeout((interval * 60 + 40) * 1000);
                conn.setUseCaches(false);
                conn.setInstanceFollowRedirects(false);
                conn.setRequestProperty("Authorization", "Bearer " + core.token());
                conn.setRequestProperty("Accept", "text/event-stream");
                conn.setRequestProperty("Accept-Encoding", "identity");
                if (!cursor.isEmpty()) conn.setRequestProperty("Last-Event-ID", cursor);
                int code = conn.getResponseCode();
                if (code == 401 || code == 403) break;
                if (code != 200 || conn.getContentType() == null ||
                    !conn.getContentType().startsWith("text/event-stream")) throw new IOException();
                try (BufferedReader in = new BufferedReader(new InputStreamReader(conn.getInputStream(), UTF_8))) {
                    String id = "", data = null;
                    update(R.string.connected);
                    String line;
                    while (running() && (line = in.readLine()) != null) {
                        if (!running()) return;
                        if (line.startsWith("id:")) id = line.substring(3).trim();
                        else if (line.startsWith("data:")) data = line.substring(5).trim();
                        else if (line.isEmpty()) {
                            if (data != null && !id.equals(cursor)) {
                                JSONObject event = new JSONObject(data);
                                Map<String, String> fields = new HashMap<>();
                                for (String k : new String[]{"title", "body", "tag", "room"}) fields.put(k, event.getString(k));
                                fields.put("device", core.id());
                                Alerts.show(this, fields);
                            }
                            if (!id.isEmpty()) cursor = id;
                            if (data != null || id.isEmpty()) delay = 2;
                            data = null;
                            id = "";
                        }
                    }
                }
            } catch (Exception ignored) {
                // Losing the network or the core is routine. Never log the authenticated request.
            } finally {
                if (conn != null) conn.disconnect();
                if (running()) active = null;
            }
            if (!running()) return;
            update(R.string.again);
            try { Thread.sleep(delay * 1000L); }
            catch (InterruptedException stopped) { return; }
            delay = Math.min(120, delay * 2);
        }
        if (running()) stopSelf();
    }
}
