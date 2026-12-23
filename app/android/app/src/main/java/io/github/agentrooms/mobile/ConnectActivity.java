package io.github.agentrooms.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.view.LayoutInflater;
import android.view.View;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

public final class ConnectActivity extends Activity {
    private CoreStore store;
    private CoreStore.Core current;
    private EditText name, address, key;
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
        name = findViewById(R.id.name);
        address = findViewById(R.id.address);
        key = findViewById(R.id.key);
        status = findViewById(R.id.status);
        connect = findViewById(R.id.connect);
        forget = findViewById(R.id.forget);
        findViewById(R.id.add).setOnClickListener(v -> edit(null));
        findViewById(R.id.back).setOnClickListener(v -> list());
        list();
        if (getIntent().getBooleanExtra("denied", false)) {
            try {
                edit(store.active());
                status.setText(R.string.denied);
            } catch (Exception error) { status.setText(R.string.storage); }
        }
        forget.setOnClickListener(v -> new AlertDialog.Builder(Lang.dialog(this))
            .setTitle(getResources().getString(R.string.remove_title, current.name())).setMessage(R.string.remove_hint)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.forget, (dialog, which) -> {
                Alerts.disconnect(this, current);
                store.forget(current.id());
                restart();
            }).show());
        connect.setOnClickListener(v -> connect());
        key.setOnEditorActionListener((v, action, e) -> {
            if (action != EditorInfo.IME_ACTION_DONE) return false;
            connect.performClick();
            return true;
        });
    }

    private void list() {
        key.setText("");
        LinearLayout rows = findViewById(R.id.cores);
        rows.removeAllViews();
        for (CoreStore.Core core : store.all()) {
            View row = LayoutInflater.from(this).inflate(R.layout.core_row, rows, false);
            ((TextView) row.findViewById(R.id.core_name)).setText(core.name());
            ((TextView) row.findViewById(R.id.core_url)).setText(core.origin());
            boolean active = core.id().equals(store.activeId());
            String state = getResources().getString(Alerts.enabled(this, core.id()) ? R.string.alerts_on : R.string.alerts_off);
            ((TextView) row.findViewById(R.id.core_state)).setText(active ?
                getResources().getString(R.string.current_core) + " · " + state : state);
            row.findViewById(R.id.select_core).setOnClickListener(v -> {
                try {
                    store.select(core.id());
                    restart();
                } catch (Exception error) {
                    edit(core);
                    status.setText(R.string.storage);
                }
            });
            row.findViewById(R.id.edit_core).setOnClickListener(v -> edit(core));
            rows.addView(row);
        }
        if (rows.getChildCount() == 0) {
            edit(null);
            if (store.activeId() != null) status.setText(R.string.storage);
            return;
        }
        ((TextView) findViewById(R.id.heading)).setText(R.string.cores);
        findViewById(R.id.form).setVisibility(View.GONE);
        findViewById(R.id.chooser).setVisibility(View.VISIBLE);
    }

    private void edit(CoreStore.Core core) {
        current = core;
        boolean add = core == null;
        ((TextView) findViewById(R.id.heading)).setText(add ? R.string.add_core : R.string.edit);
        findViewById(R.id.chooser).setVisibility(View.GONE);
        findViewById(R.id.form).setVisibility(View.VISIBLE);
        findViewById(R.id.back).setVisibility(((LinearLayout) findViewById(R.id.cores)).getChildCount() == 0 ?
            View.GONE : View.VISIBLE);
        name.setText(add ? "" : core.name());
        address.setText(add ? "" : core.origin());
        address.setEnabled(add);
        key.setText("");
        key.setHint(add ? R.string.key_hint : R.string.key_keep);
        status.setText(add ? R.string.hint : R.string.edit_hint);
        connect.setText(add ? R.string.connect : R.string.apply);
        forget.setVisibility(add ? View.GONE : View.VISIBLE);
    }

    private void restart() {
        startActivity(new Intent(this, MainActivity.class)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
    }

    private void busy(boolean busy) {
        address.setEnabled(!busy && current == null);
        for (View v : new View[]{name, key, connect, forget, findViewById(R.id.back)}) v.setEnabled(!busy);
    }

    private void connect() {
        String origin;
        String token = key.getText().toString().trim();
        try {
            origin = current == null ? CoreStore.origin(address.getText().toString()) : current.origin();
            if (current != null && token.isEmpty()) {
                save(origin, current.token(), null);
                return;
            }
            if (!token.matches("[!-~]+")) throw new IllegalArgumentException();
        } catch (IllegalArgumentException error) {
            status.setText(R.string.invalid);
            return;
        }
        if (current == null && store.all().stream().anyMatch(other -> origin.equals(other.origin()))) {
            status.setText(R.string.duplicate);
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
                save(origin, token, info);
            });
        }, "check-core").start();
    }

    private void save(String origin, String token, CoreInfo.Info info) {
        try {
            String id = store.save(current == null ? null : current.id(), origin, token, name.getText().toString());
            if (info != null) {
                Lang.save(this, origin, info.english());
                store.options(this, id).edit().putBoolean("fcm", info.fcm()).apply();
            }
            key.setText("");
            restart();
        } catch (Exception error) { status.setText(R.string.storage); }
    }
}
