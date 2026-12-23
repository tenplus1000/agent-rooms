package io.github.agentrooms.mobile;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;

/** Only our immutable notification intent can change the selected core. The launcher is exported. */
public final class OpenAlert extends Activity {
    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        CoreStore store = new CoreStore(this);
        String id = getIntent().getStringExtra("core");
        try {
            if (id == null || store.get(id) == null) return;
            Intent page = new Intent(this, MainActivity.class).putExtra("core", id)
                .putExtra("room", getIntent().getStringExtra("room"));
            if (!id.equals(store.activeId())) {
                store.select(id);
                page.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
            }
            startActivity(page);
        } catch (Exception ignored) { /* Never open the same room number on a different core. */ }
        finally { finish(); }
    }
}
