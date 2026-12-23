package io.github.agentrooms.mobile;

import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

@CapacitorPlugin(name = "Rooms")
public final class RoomsPlugin extends Plugin {
    @PluginMethod public void settings(PluginCall call) {
        MainActivity activity = (MainActivity) getActivity();
        activity.runOnUiThread(() -> {
            if (call.getBoolean("connection", false)) activity.connect(call.getBoolean("denied", false));
            else Alerts.settings(activity);
            call.resolve();
        });
    }

    @PluginMethod public void language(PluginCall call) {
        ((MainActivity) getActivity()).language(call.getString("language"));
        call.resolve();
    }
}
