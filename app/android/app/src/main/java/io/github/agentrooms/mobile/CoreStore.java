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
    record Core(String id, String origin, String token) {}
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

    Core active() throws Exception {
        String id = data.getString("active", null);
        if (id == null) return null;
        String[] parts = data.getString("core." + id, "").split(":");
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, Base64.decode(parts[0], Base64.NO_WRAP)));
        cipher.updateAAD(id.getBytes(UTF_8));
        JSONObject obj = new JSONObject(new String(cipher.doFinal(Base64.decode(parts[1], Base64.NO_WRAP)), UTF_8));
        return new Core(id, origin(obj.getString("origin")), obj.getString("token"));
    }

    void save(String id, String url, String token) throws Exception {
        if (id == null) id = UUID.randomUUID().toString();
        String json = new JSONObject().put("origin", origin(url)).put("token", token).toString();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key());
        cipher.updateAAD(id.getBytes(UTF_8));
        String record = Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP) + ":" +
            Base64.encodeToString(cipher.doFinal(json.getBytes(UTF_8)), Base64.NO_WRAP);
        SharedPreferences.Editor edit = data.edit();
        String previous = data.getString("active", null);
        if (previous != null && !previous.equals(id)) edit.remove("core." + previous);
        if (!edit.putString("core." + id, record).putString("active", id).commit()) {
            throw new IOException();
        }
    }

    void forget() {
        data.edit().remove("core." + data.getString("active", "")).remove("active").apply();
    }
}
