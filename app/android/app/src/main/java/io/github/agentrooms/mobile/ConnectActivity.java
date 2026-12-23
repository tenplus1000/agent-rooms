package io.github.agentrooms.mobile;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.view.View;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;

public final class ConnectActivity extends Activity {
    private CoreStore store;
    private CoreStore.Core current;
    private EditText address, key;
    private TextView status;
    private Button connect, forget;

    @Override protected void attachBaseContext(Context base) {
        super.attachBaseContext(Lang.wrap(base));
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        setContentView(R.layout.connect);
        store = new CoreStore(this);
        address = findViewById(R.id.address);
        key = findViewById(R.id.key);
        status = findViewById(R.id.status);
        connect = findViewById(R.id.connect);
        forget = findViewById(R.id.forget);
        try {
            current = store.active();
            if (current != null) address.setText(current.origin() + "/");
            else forget.setVisibility(View.GONE);
        } catch (Exception error) {
            status.setText(R.string.storage);
        }
        if (getIntent().getBooleanExtra("denied", false)) status.setText(R.string.denied);
        forget.setOnClickListener(v -> {
            Alerts.disconnect(this);
            store.forget();
            restart();
        });
        connect.setOnClickListener(v -> connect());
        key.setOnEditorActionListener((v, action, e) -> {
            if (action != EditorInfo.IME_ACTION_DONE) return false;
            connect.performClick();
            return true;
        });
    }

    private void restart() {
        startActivity(new Intent(this, MainActivity.class)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
    }

    private void busy(boolean busy) {
        for (View v : new View[]{address, key, connect, forget}) v.setEnabled(!busy);
    }

    private void connect() {
        String origin;
        String token = key.getText().toString().trim();
        try {
            origin = CoreStore.origin(address.getText().toString());
            if (!token.matches("[!-~]+")) throw new IllegalArgumentException();
        } catch (IllegalArgumentException error) {
            status.setText(R.string.invalid);
            return;
        }
        busy(true);
        status.setText(R.string.checking);
        new Thread(() -> {
            CoreInfo.Info info;
            try {
                info = CoreInfo.read(origin, token);
            } catch (Exception error) {
                runOnUiThread(() -> {
                    busy(false);
                    status.setText(CoreInfo.problem(error).text);
                    key.selectAll();
                });
                return;
            }
            runOnUiThread(() -> {
                if (isFinishing() || isDestroyed()) return;
                busy(false);
                try {
                    boolean changed = current != null && !origin.equals(current.origin());
                    if (changed) Alerts.disconnect(this);
                    else stopService(new Intent(this, NotificationService.class));
                    store.save(current == null || changed ? null : current.id(), origin, token);
                    Lang.save(this, origin, info.english());
                    Alerts.prefs(this).edit().putBoolean("fcm", info.fcm()).apply();
                    key.setText("");
                    restart();
                } catch (Exception error) {
                    status.setText(R.string.storage);
                }
            });
        }, "check-core").start();
    }
}
