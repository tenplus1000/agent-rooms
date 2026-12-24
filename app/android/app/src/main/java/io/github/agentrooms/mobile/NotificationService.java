package io.github.agentrooms.mobile;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.drawable.Icon;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;
import android.service.notification.StatusBarNotification;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.URL;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

import static java.nio.charset.StandardCharsets.UTF_8;

/** A user-started messaging connection. Reconnect only while the user wants notifications. */
public final class NotificationService extends Service {
    private static final int ID = 117;
    private static final long ALERT_MS = 15000;
    private record Stream(CoreStore.Core core, int minutes, boolean clips, boolean texts, boolean awake) {}
    private final Map<String, Reader> readers = new HashMap<>();
    private CoreStore.NotificationSource clipboard;
    private boolean shown;
    private PowerManager.WakeLock alerting;
    // SharedPreferences only keeps a weak reference to its listeners.
    private final SharedPreferences.OnSharedPreferenceChangeListener language = (prefs, origin) -> translate();

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onCreate() {
        super.onCreate();
        PowerManager power = getSystemService(PowerManager.class);
        alerting = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "agent-rooms:alert");
        alerting.setReferenceCounted(false);
        Lang.prefs(this).registerOnSharedPreferenceChangeListener(language);
    }

    private static long asleep() { return SystemClock.elapsedRealtime() - SystemClock.uptimeMillis(); }

    /** Posted once per service start. Posting again on a reconnect would bring back a status the user swiped away. */
    private Notification status() {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
            PendingIntent.FLAG_IMMUTABLE);
        Context text = Lang.wrap(this);
        Notification.Builder status = new Notification.Builder(this, Alerts.STATUS)
            .setSmallIcon(R.drawable.ic_notify).setContentTitle(getString(R.string.app_name))
            .setContentText(text.getString(R.string.connected))
            .setOnlyAlertOnce(true).setContentIntent(open).setCategory(Notification.CATEGORY_SERVICE);
        if (clipboard != null) {
            String label = clipboard.label(text);
            if (label != null) status.setSubText(text.getString(R.string.sync_target, label));
            // Android 10+: a background app cannot read the clipboard, so the text goes to the computer when tapped.
            PendingIntent send = PendingIntent.getActivity(this, 1, new Intent(this, ToComputer.class)
                .setAction(clipboard.id()).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK), PendingIntent.FLAG_IMMUTABLE);
            status.addAction(new Notification.Action.Builder(Icon.createWithResource(this, R.drawable.ic_notify),
                text.getString(R.string.to_computer), send).build());
        }
        return status.build();
    }

    /** The room language or the clipboard switch changed. Leave the status alone if the user swiped it away. */
    private void translate() {
        NotificationManager manager = getSystemService(NotificationManager.class);
        for (StatusBarNotification shown : manager.getActiveNotifications())
            if (shown.getId() == ID) manager.notify(ID, status());
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        CoreStore store = new CoreStore(this);
        Map<String, Stream> wanted = new HashMap<>();
        CoreStore.NotificationSource previous = clipboard;
        clipboard = null;
        List<CoreStore.Core> cores = store.all();
        for (CoreStore.Core core : cores) {
            String id = core.id();
            if (!Alerts.enabled(this, id) || Alerts.fcm(this, id)) continue;
            SharedPreferences prefs = store.options(this, id);
            boolean clips = id.equals(store.activeId()) && prefs.getBoolean("clipboard", true);
            if (clips) clipboard = CoreStore.notificationSource(cores, id);
            wanted.put(id, new Stream(core, prefs.getInt("minutes", 2), clips,
                prefs.getBoolean("text", false), prefs.getBoolean("awake", true)));
        }
        readers.entrySet().removeIf(entry -> {
            Reader reader = entry.getValue();
            if (reader.stream.equals(wanted.get(entry.getKey()))) return false;
            reader.close();
            return true;
        });
        if (wanted.isEmpty()) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!shown) {
            Alerts.statusChannel(this);
            startForeground(ID, status());
            shown = true;
        } else if (!java.util.Objects.equals(previous, clipboard)) translate();
        for (Stream stream : wanted.values()) {
            if (readers.containsKey(stream.core().id())) continue;
            Reader reader = new Reader(stream);
            readers.put(stream.core().id(), reader);
            reader.start();
        }
        return START_STICKY;
    }

    @Override public void onDestroy() {
        Lang.prefs(this).unregisterOnSharedPreferenceChangeListener(language);
        readers.values().forEach(Reader::close);
        readers.clear();
        super.onDestroy();
    }

    /** Lets the core log when this phone handled the alert and if it was asleep. Best effort, never delays the next one. */
    private void report(CoreStore.Core core, String event, boolean shown, long slept, boolean held) {
        boolean screen = getSystemService(PowerManager.class).isInteractive();
        new Thread(() -> {
            HttpsURLConnection conn = null;
            try {
                conn = (HttpsURLConnection) new URL(core.origin() + "/api/push/seen").openConnection();
                conn.setConnectTimeout(10000);
                conn.setReadTimeout(10000);
                conn.setInstanceFollowRedirects(false);
                conn.setRequestMethod("POST");
                conn.setDoOutput(true);
                conn.setRequestProperty("Authorization", "Bearer " + core.token());
                conn.setRequestProperty("Content-Type", "application/json");
                conn.getOutputStream().write(new JSONObject().put("id", event).put("shown", shown)
                    .put("slept", slept / 1000).put("screen", screen).put("awake", held).toString().getBytes(UTF_8));
                conn.getResponseCode();
            } catch (Exception ignored) {
                // An older core has no such route, and the alert has been handled anyway.
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "alert-seen").start();
    }

    /** What was copied on the computer. Writing needs no focus and works on a locked phone. Reading would need both. */
    private void copy(String text) {
        try {
            getSystemService(ClipboardManager.class).setPrimaryClip(RoomsPlugin.clip(text, false));
        } catch (RuntimeException ignored) { /* Too large for the system, or no clipboard. Never log the text. */ }
    }

    /** Independent retry, cursor, network connection and power policy for each enabled core. */
    private final class Reader extends Thread {
        final Stream stream;
        final PowerManager.WakeLock awake;
        private volatile HttpsURLConnection active;
        private volatile boolean closed;

        Reader(Stream stream) {
            super("rooms-notifications");
            this.stream = stream;
            awake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "agent-rooms:connection");
            awake.setReferenceCounted(false);
        }

        private boolean running() { return !closed && !isInterrupted(); }

        void close() {
            closed = true;
            interrupt();
            keepAwake(false);
            HttpsURLConnection conn = active;
            if (conn != null) new Thread(conn::disconnect, "close-notifications").start();
        }

        /** A foreground service keeps its process, not the CPU. Asleep, neither the read, its timeout nor the retry delay runs. */
        private synchronized void keepAwake(boolean wanted) {
            if (wanted && stream.awake() && running()) awake.acquire();
            else if (awake.isHeld()) awake.release();
        }

        @Override public void run() {
            try { listen(stream.core(), stream.minutes(), stream.clips(), stream.texts()); }
            finally {
                keepAwake(false);
                new android.os.Handler(getMainLooper()).post(() -> {
                    if (readers.remove(stream.core().id(), this) && readers.isEmpty()) stopSelf();
                });
            }
        }

        private void listen(CoreStore.Core core, int interval, boolean clips, boolean texts) {
            int delay = 2;
            String cursor = "";
            while (running()) {
                HttpsURLConnection conn = null;
                try {
                    keepAwake(true);
                    conn = (HttpsURLConnection) new URL(core.origin() + "/api/notifications?heartbeat=" + interval
                        + (clips ? "&clipboard=1" : "") + (texts ? "&text=1" : "")).openConnection();
                    active = conn;
                    if (!running()) return;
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
                    // A core without this route, for example after going back to an old version. Retrying cannot help.
                    if (code == 404 && conn.getHeaderField("X-Rooms-Lang") != null) {
                        Alerts.outdated(NotificationService.this, core);
                        break;
                    }
                    if (code != 200 || conn.getContentType() == null ||
                        !conn.getContentType().startsWith("text/event-stream")) throw new IOException();
                    try (BufferedReader in = new BufferedReader(new InputStreamReader(conn.getInputStream(), UTF_8))) {
                        String id = "", kind = "", data = null, lang = conn.getHeaderField("X-Rooms-Lang");
                        if (lang != null) Lang.save(NotificationService.this, core.origin(), "en".equals(lang));
                        String line;
                        long slept = asleep();
                        while (running() && (line = in.readLine()) != null) {
                            if (!running()) return;
                            if (line.startsWith("id:")) id = line.substring(3).trim();
                            else if (line.startsWith("event:")) kind = line.substring(6).trim();
                            else if (line.startsWith("data:")) data = line.substring(5).trim();
                            else if (line.isEmpty()) {
                                if (data != null && "clipboard".equals(kind)) {
                                    Context app = NotificationService.this;
                                    if (clips && core.id().equals(new CoreStore(app).activeId()) && Alerts.clipboard(app))
                                        copy(new JSONObject(data).getString("text"));
                                } else if (data != null && kind.isEmpty() && !id.equals(cursor)) {
                                    JSONObject event = new JSONObject(data);
                                    Map<String, String> fields = new HashMap<>();
                                    for (String k : new String[]{"title", "body", "tag", "room"}) fields.put(k, event.getString(k));
                                    fields.put("text", event.optString("text"));
                                    fields.put("device", core.id());
                                    // A packet wakes the CPU only briefly. Stay awake until the alert is up and reported.
                                    alerting.acquire(ALERT_MS);
                                    report(core, id, Alerts.show(NotificationService.this, fields), asleep() - slept, awake.isHeld());
                                }
                                if (!id.isEmpty()) cursor = id;
                                if (data != null || id.isEmpty()) delay = 2;
                                data = null;
                                id = kind = "";
                                slept = asleep();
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
                if (delay == 120) keepAwake(false);     // No network for minutes: let the phone sleep between tries.
                try { Thread.sleep(delay * 1000L); }
                catch (InterruptedException stopped) { return; }
                delay = Math.min(120, delay * 2);
            }
        }
    }
}
