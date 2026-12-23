package io.github.agentrooms.mobile;

import android.content.ClipData;
import android.content.ClipboardManager;
import android.os.PersistableBundle;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

@CapacitorPlugin(name = "Rooms")
public final class RoomsPlugin extends Plugin {
    /**
     * Version of what the page can ask this app to do, given to it as window.roomsAndroid.version. The page always is
     * the core's latest and may be newer than the app. Raise it with every new method and note it in APK_SINCE in
     * rooms/web/index.html, so that the page hides what an older app cannot do.
     */
    static final int VERSION = 2;

    @PluginMethod public void settings(PluginCall call) {
        MainActivity activity = (MainActivity) getActivity();
        activity.runOnUiThread(() -> {
            if (call.getBoolean("connection", false)) activity.connect(call.getBoolean("denied", false));
            else Alerts.settings(activity);
            call.resolve();
        });
    }

    // Capacitor logging is off (MainActivity), so the text does not reach logcat.
    @PluginMethod public void copy(PluginCall call) {
        ClipData clip = clip(call.getString("text", ""), call.getBoolean("secret", false));
        getActivity().runOnUiThread(() -> {
            try {
                getContext().getSystemService(ClipboardManager.class).setPrimaryClip(clip);
                call.resolve();
            } catch (RuntimeException error) { call.reject("clipboard"); }
        });
    }

    static ClipData clip(String text, boolean secret) {
        ClipData clip = ClipData.newPlainText("", text);
        if (secret) {      // Android 13+ hides the preview; older versions ignore the extra.
            PersistableBundle extras = new PersistableBundle();
            extras.putBoolean("android.content.extra.IS_SENSITIVE", true);
            clip.getDescription().setExtras(extras);
        }
        return clip;
    }

    /** Clipboard sync on this phone. Without "on" it only answers. "live": the connection it needs is switched on. */
    @PluginMethod public void clipboard(PluginCall call) {
        Boolean on = call.getBoolean("on");
        if (on != null) Alerts.clipboard((MainActivity) getActivity(), on);
        call.resolve(new JSObject().put("on", Alerts.clipboard(getContext()))
            .put("live", Alerts.enabled(getContext()) && !Alerts.fcm(getContext())));
    }

    @PluginMethod public void language(PluginCall call) {
        ((MainActivity) getActivity()).language(call.getString("language"));
        call.resolve();
    }
}
