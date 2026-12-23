package io.github.agentrooms.mobile;

import android.content.Intent;
import android.net.Uri;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.widget.Toast;
import androidx.activity.OnBackPressedCallback;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebViewClient;
import com.getcapacitor.CapConfig;
import java.io.IOException;
import java.io.InputStream;
import java.util.Collections;
import java.util.Scanner;
import org.json.JSONObject;

public final class MainActivity extends BridgeActivity {
    private CoreStore.Core core;
    private boolean opening, initialized;
    private volatile boolean english;

    @Override protected void load() {
        try {
            core = new CoreStore(this).active();
        } catch (Exception error) {
            Toast.makeText(this, R.string.storage, Toast.LENGTH_LONG).show();
        }
        if (core == null) {
            connect(false);
            finish();
            return;
        }
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            Toast.makeText(this, R.string.webview, Toast.LENGTH_LONG).show();
            finish();
            return;
        }
        english = getSharedPreferences("display", MODE_PRIVATE).getBoolean(core.origin(), false);
        config = new CapConfig.Builder(this)
            .setHostname(Uri.parse(core.origin()).getAuthority()).setStartPath("/boot.html")
            .setLoggingEnabled(false).setWebContentsDebuggingEnabled(false)
            .setResolveServiceWorkerRequests(false).create();
        registerPlugin(RoomsPlugin.class);
        super.load();
        WebView web = bridge.getWebView();
        findViewById(android.R.id.content).setBackgroundColor(0xff0e1116);
        new androidx.core.view.WindowInsetsControllerCompat(getWindow(), web).setAppearanceLightStatusBars(false);
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(android.R.id.content), (view, insets) -> {
            Insets i = insets.getInsets(WindowInsetsCompat.Type.systemBars() |
                WindowInsetsCompat.Type.displayCutout() | WindowInsetsCompat.Type.ime());
            view.setPadding(i.left, i.top, i.right, i.bottom);
            return WindowInsetsCompat.CONSUMED;
        });
        // Bind the credential only to this document. No key in a URL, Web Storage or plugin result.
        try (Scanner scanner = new Scanner(getAssets().open("auth.js"), "UTF-8")) {
            String script = scanner.useDelimiter("\\A").next();
            WebViewCompat.addDocumentStartJavaScript(web, script + "(" + JSONObject.quote(core.token()) + ");",
                Collections.singleton(core.origin()));
        } catch (IOException error) {
            throw new IllegalStateException(error);
        }
        bridge.setWebViewClient(new RoomsClient());
        String room = requestedRoom(getIntent());
        web.loadUrl(core.origin() + "/" + (room == null ? "" : "?room=" + room));
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override public void handleOnBackPressed() {
                if (web.canGoBack()) web.goBack();
                else moveTaskToBack(true);
            }
        });
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] grants) {
        if (request == Alerts.REQUEST) Alerts.update(this);
        else super.onRequestPermissionsResult(request, permissions, grants);
    }

    void connect(boolean denied) {
        if (opening) return;
        opening = true;
        startActivity(new Intent(this, ConnectActivity.class).putExtra("denied", denied));
    }

    @Override public void onResume() {
        super.onResume();
        opening = false;
        if (bridge != null && !initialized) {
            initialized = true;
            Alerts.init(this, core);
        }
    }

    void language(String lang) {
        english = "en".equals(lang);
        getSharedPreferences("display", MODE_PRIVATE).edit().putBoolean(core.origin(), english).apply();
    }

    private String requestedRoom(Intent intent) {
        String room = intent.getStringExtra("room");
        return core != null && core.id().equals(intent.getStringExtra("core")) &&
            room != null && room.matches("[RD][0-9]+") ? room : null;
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        String room = requestedRoom(intent);
        if (bridge != null && room != null) {
            bridge.getWebView().evaluateJavascript("openPushedRoom(" + JSONObject.quote(room) + ")", null);
        }
    }

    private final class RoomsClient extends BridgeWebViewClient {
        RoomsClient() { super(MainActivity.this.bridge); }

        @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
            if (!req.isForMainFrame()) return false;
            Uri uri = req.getUrl();
            if ("https".equals(uri.getScheme()) || "http".equals(uri.getScheme())) {
                try { startActivity(new Intent(Intent.ACTION_VIEW, uri)); }
                catch (android.content.ActivityNotFoundException ignored) {}
            }
            return true;
        }

        @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest req) {
            Uri uri = req.getUrl();
            if (!uri.toString().startsWith(core.origin() + "/")) {
                return req.isForMainFrame() ? blocked() : null;
            }
            String path = uri.getPath();
            if (!req.isForMainFrame() && path.startsWith("/api/")) return null;
            if (req.isForMainFrame() && "/".equals(path)) {
                try {
                    InputStream html = getAssets().open(english ? "public/en.html" : "public/index.html");
                    return new WebResourceResponse("text/html", "UTF-8", 200, "OK",
                        Collections.singletonMap("Content-Security-Policy",
                            "script-src 'unsafe-inline' " + core.origin() + "/driver.js.iife.js; object-src 'none'; base-uri 'none'"), html);
                } catch (IOException error) { return blocked(); }
            }
            if ("/boot.html".equals(path) || "/driver.css".equals(path) || "/driver.js.iife.js".equals(path)
                || "/favicon.svg".equals(path) || "/apple-touch-icon.png".equals(path)) {
                return super.shouldInterceptRequest(view, req);
            }
            return blocked();
        }

        private WebResourceResponse blocked() {
            return new WebResourceResponse("text/plain", "UTF-8", 403, "Forbidden", null, null);
        }
    }
}
