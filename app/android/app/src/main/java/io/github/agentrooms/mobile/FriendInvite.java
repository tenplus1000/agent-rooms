package io.github.agentrooms.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.os.Bundle;
import java.util.List;

/** A link may supply one opaque fragment. Only the user chooses a saved core. */
public final class FriendInvite extends Activity {
    static final String PREFIX = "agentrooms://friends/#invite=";

    static String target(String link) {
        if (link == null || link.length() > 4096 || !link.startsWith(PREFIX)) return null;
        String value = link.substring(PREFIX.length());
        return value.matches("[A-Za-z0-9_-]{1,4000}={0,2}") ? "friends#invite=" + value : null;
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        Intent intent = getIntent();
        String target = target(Intent.ACTION_SEND.equals(intent.getAction())
            ? intent.getStringExtra(Intent.EXTRA_TEXT) : intent.getDataString());
        if (target == null) { finish(); return; }
        List<CoreStore.Core> cores = new CoreStore(this).all();
        AlertDialog.Builder picker = new AlertDialog.Builder(Lang.dialog(this))
            .setTitle(R.string.friend_choose).setOnCancelListener(d -> finish())
            .setNegativeButton(android.R.string.cancel, (d, i) -> finish());
        if (cores.isEmpty()) {
            picker.setMessage(R.string.friend_connect);
        } else {
            String[] labels = new String[cores.size()];
            for (int i = 0; i < labels.length; i++) {
                CoreStore.Core core = cores.get(i);
                labels[i] = core.name() + "\n" + core.origin();
            }
            picker.setItems(labels, (d, i) -> {
                startActivity(new Intent(this, OpenAlert.class).putExtra("core", cores.get(i).id())
                    .putExtra("room", target));
                finish();
            });
        }
        picker.show();
    }
}
