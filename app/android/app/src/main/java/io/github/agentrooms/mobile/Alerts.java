package io.github.agentrooms.mobile;

import android.Manifest;
import android.app.AlertDialog;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Build;
import android.widget.Toast;
import android.widget.ArrayAdapter;
import android.widget.RadioGroup;
import android.widget.Spinner;
import android.widget.Switch;
import android.view.LayoutInflater;
import android.view.View;
import android.net.Uri;
import android.provider.Settings;
import java.util.Map;

final class Alerts {
    static final int REQUEST = 433;
    static final String NORMAL = "rooms.general", URGENT = "rooms.urgent", STATUS = "rooms.connection";

    static SharedPreferences prefs(Context context) {
        CoreStore store = new CoreStore(context);
        return store.options(context, store.activeId());
    }

    static SharedPreferences prefs(Context context, String id) {
        return new CoreStore(context).options(context, id);
    }

    /** Creating an existing channel again only renames it. The user's own channel settings stay. */
    static void channels(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        Context text = Lang.wrap(context);
        manager.createNotificationChannel(new NotificationChannel(NORMAL, text.getString(R.string.normal),
            NotificationManager.IMPORTANCE_DEFAULT));
        manager.createNotificationChannel(new NotificationChannel(URGENT, text.getString(R.string.urgent),
            NotificationManager.IMPORTANCE_HIGH));
        if (manager.getNotificationChannel(STATUS) != null) statusChannel(context);
    }

    /** Only phones that have used the persistent connection get this one. */
    static void statusChannel(Context context) {
        context.getSystemService(NotificationManager.class).createNotificationChannel(new NotificationChannel(STATUS,
            Lang.wrap(context).getString(R.string.live), NotificationManager.IMPORTANCE_MIN));
    }

    static boolean enabled(Context context) {
        return enabled(context, new CoreStore(context).activeId());
    }

    static boolean enabled(Context context, String id) {
        return new CoreStore(context).contains(id) && prefs(context, id).getInt("mode", 0) != 0 &&
            context.getSystemService(NotificationManager.class).areNotificationsEnabled();
    }

    static boolean fcm(Context context) {
        return fcm(context, new CoreStore(context).activeId());
    }

    static boolean fcm(Context context, String id) {
        return Messaging.available() && new CoreStore(context).contains(id) && prefs(context, id).getBoolean("fcm", false);
    }

    /** Clipboard sync on this phone, on by default. */
    static boolean clipboard(Context context) {
        return prefs(context).getBoolean("clipboard", true);
    }

    /** Whether each conversation keeps its own alerts apart. Off: Android bundles the app's alerts as it sees fit. */
    static boolean apart(Context context) {
        return prefs(context).getBoolean("apart", false);
    }

    /** Whether alerts on this phone may show the start of the message. Off: the core does not even send it. */
    static boolean text(Context context) {
        return prefs(context).getBoolean("text", false);
    }

    static void clipboard(MainActivity activity, boolean on) {
        prefs(activity).edit().putBoolean("clipboard", on).apply();
        if (enabled(activity) && !fcm(activity)) update(activity);
    }

    static void disconnect(Context context, CoreStore.Core core) {
        if (fcm(context, core.id())) Messaging.sync(context, core, false);
        SharedPreferences options = prefs(context, core.id());
        boolean explained = options.getBoolean("explained", false);
        options.edit().clear().putBoolean("explained", explained).apply();
        Lang.prefs(context).edit().remove(core.origin()).apply();
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        for (android.service.notification.StatusBarNotification item : manager.getActiveNotifications()) {
            if (item.getTag() != null && item.getTag().startsWith(core.id() + ":"))
                manager.cancel(item.getTag(), item.getId());
        }
        refreshService(context);
    }

    private static void refreshService(Context context) {
        Intent service = new Intent(context, NotificationService.class);
        for (CoreStore.Core core : new CoreStore(context).all()) {
            if (enabled(context, core.id()) && !fcm(context, core.id())) {
                context.startForegroundService(service);
                return;
            }
        }
        context.stopService(service);
    }

    static void init(MainActivity activity, CoreStore.Core core) {
        channels(activity);

        if (!Messaging.available()) {
            activate(activity);
            return;
        }
        // Start existing streams without waiting for a possibly offline selected core.
        refreshService(activity);
        for (CoreStore.Core other : new CoreStore(activity).all()) {
            if (!other.id().equals(core.id()) && fcm(activity, other.id()) && enabled(activity, other.id()))
                Messaging.sync(activity, other, true);
        }
        // The server may gain or lose its service account after pairing.
        new Thread(() -> {
            try {
                CoreInfo.Info info = CoreInfo.read(core.origin(), core.token());
                if (activity.isDestroyed() || activity.isFinishing()) return;
                prefs(activity, core.id()).edit().putBoolean("fcm", info.fcm()).apply();
            } catch (Exception ignored) { /* Retain the last known transport when offline. */ }
            activity.runOnUiThread(() -> {
                if (!activity.isFinishing() && !activity.isDestroyed() &&
                    activity.getLifecycle().getCurrentState().isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED))
                    activate(activity);
            });
        }, "notification-config").start();
    }

    private static void activate(MainActivity activity) {
        if (fcm(activity) && enabled(activity)) update(activity);
        else refreshService(activity);
        SharedPreferences device = prefs(activity, null);
        if (!fcm(activity) && !device.getBoolean("explained", false)) {
            device.edit().putBoolean("explained", true).apply();
            new AlertDialog.Builder(Lang.dialog(activity)).setTitle(R.string.power_title).setMessage(R.string.power_hint)
                .setPositiveButton(R.string.battery, (dialog, which) -> battery(activity))
                .setNegativeButton(R.string.later, null).show();
        }
    }

    private static void battery(MainActivity activity) {
        activity.startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
            Uri.parse("package:" + activity.getPackageName())));
    }

    static void settings(MainActivity activity) {
        SharedPreferences options = prefs(activity);
        boolean firebase = fcm(activity);
        Context text = Lang.dialog(activity);
        View panel = LayoutInflater.from(text).inflate(R.layout.notifications, null);
        Switch on = panel.findViewById(R.id.enabled);
        on.setText(firebase ? R.string.push : R.string.live);
        on.setChecked(options.getInt("mode", 0) != 0);
        RadioGroup mode = panel.findViewById(R.id.mode);
        mode.check(options.getInt("mode", 0) == 2 ? R.id.urgent : R.id.general);
        panel.findViewById(R.id.live_hint).setVisibility(firebase ? View.GONE : View.VISIBLE);
        panel.findViewById(R.id.sse).setVisibility(firebase ? View.GONE : View.VISIBLE);
        panel.findViewById(R.id.battery).setOnClickListener(view -> battery(activity));
        Switch awake = panel.findViewById(R.id.awake);
        awake.setChecked(options.getBoolean("awake", true));
        Switch apart = panel.findViewById(R.id.apart);
        apart.setChecked(apart(activity));
        Switch message = panel.findViewById(R.id.message);
        message.setChecked(text(activity));
        Spinner heartbeat = panel.findViewById(R.id.heartbeat);
        Integer[] intervals = {1, 2, 3, 5, 10, 15};
        heartbeat.setAdapter(new ArrayAdapter<>(text, android.R.layout.simple_spinner_dropdown_item, intervals));
        heartbeat.setSelection(java.util.Arrays.asList(intervals).indexOf(options.getInt("minutes", 2)));
        new AlertDialog.Builder(text).setTitle(R.string.options).setView(panel)
            .setNeutralButton(R.string.cores, (dialog, which) -> activity.connect(false))
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.apply, (dialog, which) -> {
                int selected = mode.getCheckedRadioButtonId() == R.id.urgent ? 2 : 1;
                options.edit().putInt("mode", on.isChecked() ? selected : 0)
                    .putInt("minutes", (Integer) heartbeat.getSelectedItem())
                    .putBoolean("awake", awake.isChecked()).putBoolean("apart", apart.isChecked())
                    .putBoolean("text", message.isChecked()).apply();
                if (on.isChecked() && Build.VERSION.SDK_INT >= 33 &&
                    activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                    activity.requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST);
                } else {
                    update(activity);
                }
            }).show();
    }

    static void update(MainActivity activity) {
        boolean receive = enabled(activity);
        if (!receive && prefs(activity).getInt("mode", 0) != 0) {
            Toast.makeText(activity, Lang.wrap(activity).getString(R.string.disabled), Toast.LENGTH_LONG).show();
            prefs(activity).edit().putInt("mode", 0).apply();
        }
        if (fcm(activity)) {
            try {
                CoreStore.Core core = new CoreStore(activity).active();
                if (core != null) Messaging.sync(activity, core, receive);
            } catch (Exception ignored) { /* Key unavailable. */ }
        }
        refreshService(activity);
    }

    /** The core cannot send alerts. Say so once instead of silently staying quiet. */
    static void outdated(Context context, CoreStore.Core core) {
        CoreStore.NotificationSource source = CoreStore.notificationSource(new CoreStore(context).all(), core.id());
        if (source == null) return;
        channels(context);
        Context text = Lang.wrap(context);
        PendingIntent open = PendingIntent.getActivity(context, 0, new Intent(context, OpenAlert.class)
            .setAction(core.id()).putExtra("core", core.id()),
            PendingIntent.FLAG_IMMUTABLE);
        String message = text.getString(R.string.old_alerts);
        context.getSystemService(NotificationManager.class).notify(core.id() + ":old-core", 1,
            new Notification.Builder(context, NORMAL).setSmallIcon(R.drawable.ic_notify)
                .setSubText(source.label(text))
                .setContentTitle(text.getString(R.string.old_title)).setContentText(message)
                .setStyle(new Notification.BigTextStyle().bigText(message))
                .setContentIntent(open).setAutoCancel(true).setOnlyAlertOnce(true).build());
    }

    /** Returns whether Android accepted the alert on a channel the user has not blocked. No alert for the room on screen. */
    static boolean show(Context context, Map<String, String> data) {
        String id = data.get("device");
        if (!enabled(context, id)) return false;
        String room = data.get("room");
        if (room == null || !room.matches("[RD][0-9]+|friends")) return false;
        try {
            CoreStore.NotificationSource source = CoreStore.notificationSource(new CoreStore(context).all(), id);
            if (source == null) return false;
            SharedPreferences options = prefs(context, id);
            if (MainActivity.viewing(id, room) || !enabled(context, id)) return false;
            channels(context);
            String channel = options.getInt("mode", 0) == 2 ? URGENT : NORMAL;
            Intent target = new Intent(context, OpenAlert.class)
                .setAction(id + ":" + room)
                .putExtra("core", id).putExtra("room", room);
            PendingIntent tap = PendingIntent.getActivity(context, room.hashCode(), target,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            // Checked again here: something sent just before the switch was turned off must not show it either.
            String excerpt = options.getBoolean("text", false) ? data.get("text") : null;
            String body = excerpt == null || excerpt.isEmpty() ? data.get("body") : excerpt;
            Notification.Builder alert = new Notification.Builder(context, channel)
                .setSmallIcon(R.drawable.ic_notify)
                .setSubText(source.label(Lang.wrap(context)))
                .setContentTitle(data.get("title")).setContentText(body)
                .setStyle(new Notification.BigTextStyle().bigText(body)).setContentIntent(tap).setAutoCancel(true)
                .setCategory(Notification.CATEGORY_MESSAGE);
            // A group of its own and no summary: Android only bundles alerts that name no group. A summary would stay
            // behind as an empty alert once the user has swiped away what it sums up.
            if (options.getBoolean("apart", false)) alert.setGroup(id + ":" + room);
            NotificationManager manager = context.getSystemService(NotificationManager.class);
            manager.notify(id + ":" + data.get("tag"), 1, alert.build());
            return manager.getNotificationChannel(channel).getImportance() != NotificationManager.IMPORTANCE_NONE;
        } catch (Exception ignored) { /* Key unavailable, or permission withdrawn. */
            return false;
        }
    }
}
