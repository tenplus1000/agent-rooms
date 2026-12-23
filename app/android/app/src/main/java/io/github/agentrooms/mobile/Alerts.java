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
import android.view.View;
import android.net.Uri;
import android.provider.Settings;
import java.util.Map;

final class Alerts {
    static final int REQUEST = 433;
    private static final String NORMAL = "rooms.general", URGENT = "rooms.urgent";

    static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("notifications", Context.MODE_PRIVATE);
    }

    private static void channels(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(NORMAL, context.getString(R.string.normal),
            NotificationManager.IMPORTANCE_DEFAULT));
        manager.createNotificationChannel(new NotificationChannel(URGENT, context.getString(R.string.urgent),
            NotificationManager.IMPORTANCE_HIGH));
    }

    static boolean enabled(Context context) {
        return prefs(context).getInt("mode", 0) != 0 &&
            context.getSystemService(NotificationManager.class).areNotificationsEnabled();
    }

    static boolean fcm(Context context) {
        return Messaging.available() && prefs(context).getBoolean("fcm", false);
    }

    static void disconnect(Context context) {
        context.stopService(new Intent(context, NotificationService.class));
        if (fcm(context) && enabled(context)) Messaging.sync(context, false);
        prefs(context).edit().remove("mode").remove("fcm").apply();
        context.getSystemService(NotificationManager.class).cancelAll();
    }

    static void init(MainActivity activity, CoreStore.Core core) {
        channels(activity);
        if (!Messaging.available()) {
            activate(activity);
            return;
        }
        // The server may gain or lose its service account after pairing.
        new Thread(() -> {
            try {
                CoreInfo.Info info = CoreInfo.read(core.origin(), core.token());
                if (activity.isDestroyed() || activity.isFinishing()) return;
                prefs(activity).edit().putBoolean("fcm", info.fcm()).apply();
            } catch (Exception ignored) { /* Retain the last known transport when offline. */ }
            activity.runOnUiThread(() -> {
                if (!activity.isFinishing() && !activity.isDestroyed() &&
                    activity.getLifecycle().getCurrentState().isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED))
                    activate(activity);
            });
        }, "notification-config").start();
    }

    private static void activate(MainActivity activity) {
        if (enabled(activity)) update(activity);
        if (!fcm(activity) && !prefs(activity).getBoolean("explained", false)) {
            prefs(activity).edit().putBoolean("explained", true).apply();
            new AlertDialog.Builder(activity).setTitle(R.string.power_title).setMessage(R.string.power_hint)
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
        View panel = activity.getLayoutInflater().inflate(R.layout.notifications, null);
        Switch on = panel.findViewById(R.id.enabled);
        on.setText(firebase ? R.string.push : R.string.live);
        on.setChecked(options.getInt("mode", 0) != 0);
        RadioGroup mode = panel.findViewById(R.id.mode);
        mode.check(options.getInt("mode", 0) == 2 ? R.id.urgent : R.id.general);
        panel.findViewById(R.id.live_hint).setVisibility(firebase ? View.GONE : View.VISIBLE);
        panel.findViewById(R.id.sse).setVisibility(firebase ? View.GONE : View.VISIBLE);
        panel.findViewById(R.id.battery).setOnClickListener(view -> battery(activity));
        Spinner heartbeat = panel.findViewById(R.id.heartbeat);
        Integer[] intervals = {1, 2, 3, 5, 10, 15};
        heartbeat.setAdapter(new ArrayAdapter<>(activity, android.R.layout.simple_spinner_dropdown_item, intervals));
        heartbeat.setSelection(java.util.Arrays.asList(intervals).indexOf(options.getInt("minutes", 2)));
        new AlertDialog.Builder(activity).setTitle(R.string.options).setView(panel)
            .setNeutralButton(R.string.edit, (dialog, which) -> activity.connect(false))
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.apply, (dialog, which) -> {
                int selected = mode.getCheckedRadioButtonId() == R.id.urgent ? 2 : 1;
                options.edit().putInt("mode", on.isChecked() ? selected : 0)
                    .putInt("minutes", (Integer) heartbeat.getSelectedItem()).apply();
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
            Toast.makeText(activity, R.string.disabled, Toast.LENGTH_LONG).show();
            prefs(activity).edit().putInt("mode", 0).apply();
        }
        Intent service = new Intent(activity, NotificationService.class);
        if (!receive || fcm(activity)) activity.stopService(service);
        if (fcm(activity)) Messaging.sync(activity, receive);
        else if (receive) activity.startForegroundService(service);
    }

    static void show(Context context, Map<String, String> data) {
        if (!enabled(context)) return;
        String room = data.get("room");
        if (room == null || !room.matches("[RD][0-9]+")) return;
        try {
            CoreStore.Core core = new CoreStore(context).active();
            if (core == null || !core.id().equals(data.get("device"))) return;
            channels(context);
            String channel = prefs(context).getInt("mode", 0) == 2 ? URGENT : NORMAL;
            Intent target = new Intent(context, MainActivity.class)
                .putExtra("core", core.id()).putExtra("room", room);
            PendingIntent tap = PendingIntent.getActivity(context, room.hashCode(), target,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            Notification alert = new Notification.Builder(context, channel)
                .setSmallIcon(R.drawable.ic_notify).setContentTitle(data.get("title"))
                .setContentText(data.get("body")).setContentIntent(tap).setAutoCancel(true)
                .setCategory(Notification.CATEGORY_MESSAGE).build();
            context.getSystemService(NotificationManager.class).notify(data.get("tag"), 1, alert);
        } catch (Exception ignored) { /* Key unavailable, or permission withdrawn. */ }
    }
}
