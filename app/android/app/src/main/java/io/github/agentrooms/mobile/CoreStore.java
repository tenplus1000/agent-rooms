package io.github.agentrooms.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import java.io.IOException;
import java.net.URI;
import java.security.GeneralSecurityException;
import java.security.KeyStore;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.json.JSONObject;

import static java.nio.charset.StandardCharsets.UTF_8;

/** One encrypted record per core. The active pointer is independent of its credentials. */
final class CoreStore {
    record Core(String id, String origin, String token, String name) {
        @Override public String toString() { return id; }
    }
    private static final String ALIAS = "agent-rooms.connections.v1";
    private final SharedPreferences data;

    CoreStore(Context context) {
        this(context.getSharedPreferences("connections", Context.MODE_PRIVATE));
    }

    CoreStore(SharedPreferences preferences) {
        data = preferences;
    }

    static String origin(String input) {
        URI uri = URI.create(input.trim());
        int port = uri.getPort();
        if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null ||
            uri.getRawUserInfo() != null || uri.getRawQuery() != null || uri.getRawFragment() != null ||
            !(uri.getRawPath().isEmpty() || uri.getRawPath().equals("/")) ||
            port == 0 || port > 65535 || uri.getRawAuthority().contains("%")) {
            throw new IllegalArgumentException();
        }
        return "https://" + uri.getHost().toLowerCase(Locale.ROOT) +
            (port == -1 || port == 443 ? "" : ":" + port);
    }

    private SecretKey key() throws GeneralSecurityException, IOException {
        KeyStore keys = KeyStore.getInstance("AndroidKeyStore");
        keys.load(null);
        if (keys.containsAlias(ALIAS)) return (SecretKey) keys.getKey(ALIAS, null);
        KeyGenerator gen = KeyGenerator.getInstance("AES", "AndroidKeyStore");
        gen.init(new KeyGenParameterSpec.Builder(ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256).build());
        return gen.generateKey();
    }

    boolean contains(String id) { return id != null && data.contains("core." + id); }

    String activeId() { return data.getString("active", null); }

    // The original connection keeps the old notification file, even after switching.
    SharedPreferences options(Context context, String id) {
        boolean first = id == null || id.equals(data.getString("first", activeId()));
        return context.getSharedPreferences(first ? "notifications" : "notifications." + id, Context.MODE_PRIVATE);
    }

    Core active() throws Exception { return get(activeId()); }

    Core get(String id) throws Exception {
        if (!contains(id)) return null;
        String[] parts = data.getString("core." + id, "").split(":");
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, Base64.decode(parts[0], Base64.NO_WRAP)));
        cipher.updateAAD(id.getBytes(UTF_8));
        JSONObject obj = new JSONObject(new String(cipher.doFinal(Base64.decode(parts[1], Base64.NO_WRAP)), UTF_8));
        String url = origin(obj.getString("origin"));
        String name = obj.optString("name").trim();
        return new Core(id, url, obj.getString("token"), name.isEmpty() ? URI.create(url).getAuthority() : name);
    }

    List<Core> all() {
        List<Core> cores = new ArrayList<>();
        for (String k : data.getAll().keySet()) {
            if (!k.startsWith("core.")) continue;
            try {
                Core core = get(k.substring(5));
                if (core != null) cores.add(core);
            } catch (Exception ignored) { /* A damaged record must not block the other connections. */ }
        }
        cores.sort(Comparator.comparing(Core::name).thenComparing(Core::origin));
        return cores;
    }

    // Keep the picker position (including cores with alerts off) so the service can translate it again.
    record NotificationSource(String id, String name, int position) {
        String label(Context text) {
            if (position == 0) return null;
            return name == null ? text.getString(R.string.numbered_core, position) : name;
        }
    }

    static NotificationSource notificationSource(List<Core> cores, String id) {
        for (int i = 0; i < cores.size(); i++) {
            Core core = cores.get(i);
            if (!core.id.equals(id)) continue;
            // Editing a key in older versions could save the default authority as the name.
            boolean unnamed = core.name.equalsIgnoreCase(URI.create(core.origin).getAuthority());
            return new NotificationSource(id, unnamed ? null : core.name, cores.size() == 1 ? 0 : i + 1);
        }
        return null;
    }

    void select(String id) throws Exception {
        if (get(id) == null || !data.edit().putString("active", id).commit()) throw new IOException();
    }

    void save(String id, String url, String token) throws Exception {
        save(id, url, token, "");
    }

    String save(String id, String url, String token, String name) throws Exception {
        url = origin(url);
        for (Core core : all()) {
            // Never carry a key to a different origin, or register the same origin twice.
            if (core.id.equals(id) != core.origin.equals(url)) throw new IllegalArgumentException();
        }
        boolean adding = id == null;
        if (adding) id = UUID.randomUUID().toString();
        else if (!contains(id)) throw new IOException();
        String json = new JSONObject().put("name", name.trim().isEmpty() ? null : name.trim()).put("origin", url).put("token", token).toString();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key());
        cipher.updateAAD(id.getBytes(UTF_8));
        String record = Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP) + ":" +
            Base64.encodeToString(cipher.doFinal(json.getBytes(UTF_8)), Base64.NO_WRAP);
        SharedPreferences.Editor edit = data.edit();
        if (!data.contains("first")) edit.putString("first", data.getString("active", id));
        if (adding) edit.putString("active", id);
        if (!edit.putString("core." + id, record).commit()) throw new IOException();
        return id;
    }

    void forget() { forget(activeId()); }

    void forget(String id) {
        SharedPreferences.Editor edit = data.edit().remove("core." + id);
        if (id != null && id.equals(activeId())) {
            List<Core> remaining = all();
            remaining.removeIf(core -> core.id.equals(id));
            if (remaining.isEmpty()) edit.remove("active").remove("first");
            else edit.putString("active", remaining.get(0).id);
        }
        edit.apply();
    }
}
