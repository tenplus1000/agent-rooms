package io.github.agentrooms.mobile;

import android.app.DownloadManager;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Looper;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.widget.TextView;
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
import com.getcapacitor.MessageHandler;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.util.Collections;
import java.util.Map;
import java.util.Scanner;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;

public final class MainActivity extends BridgeActivity {
    /** The activity in the foreground, if any. Cleared as soon as the user leaves or the screen turns off. */
    private static volatile MainActivity front;
    private CoreStore.Core core;
    private boolean opening, initialized, ready;
    /** Why the core's page is not on screen. Null while it loads and once it is there. */
    private volatile CoreInfo.Problem problem;
    /** The document now being loaded holds the core's page, not the empty stand-in of a failed attempt. */
    private volatile boolean fetched;
    private View cover;
    private String heading;
    private PhotoPickerClient photos;

    @Override protected void load() {
        try {
            core = new CoreStore(this).active();
        } catch (Exception error) {
            Toast.makeText(this, Lang.wrap(this).getString(R.string.storage), Toast.LENGTH_LONG).show();
        }
        if (core == null) {
            connect(false);
            finish();
            return;
        }
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            Toast.makeText(this, Lang.wrap(this).getString(R.string.webview), Toast.LENGTH_LONG).show();
            finish();
            return;
        }
        config = new CapConfig.Builder(this)
            .setHostname(Uri.parse(core.origin()).getAuthority()).setStartPath("/index.html")
            .setLoggingEnabled(false).setWebContentsDebuggingEnabled(false)
            .setResolveServiceWorkerRequests(false).create();
        registerPlugin(RoomsPlugin.class);
        super.load();
        WebView web = bridge.getWebView();
        photos = new PhotoPickerClient(bridge, this);
        web.setWebChromeClient(photos);
        findViewById(android.R.id.content).setBackgroundColor(0xff0e1116);
        new androidx.core.view.WindowInsetsControllerCompat(getWindow(), web).setAppearanceLightStatusBars(false);
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(android.R.id.content), (view, insets) -> {
            // Not the keyboard: Capacitor's SystemBars has already made room for it on the decor view.
            Insets i = insets.getInsets(WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout());
            view.setPadding(i.left, i.top, i.right, i.bottom);
            return WindowInsetsCompat.CONSUMED;
        });
        // The page comes from the core, so it only gets this app's own plugin, not Capacitor's built-in ones.
        MessageHandler.Interceptor calls = bridge.getCallInterceptor("message");
        bridge.registerInterceptor("message", call -> {
            if ("Rooms".equals(call.getString("pluginId"))) calls.intercept(call);
        });
        // Bind the credential only to this document. No key in a URL, Web Storage or plugin result.
        try (Scanner scanner = new Scanner(getAssets().open("auth.js"), "UTF-8")) {
            String script = scanner.useDelimiter("\\A").next();
            WebViewCompat.addDocumentStartJavaScript(web, script + "(" + JSONObject.quote(core.token()) + "," + RoomsPlugin.VERSION
                + "," + JSONObject.quote(core.name()) + ");",
                Collections.singleton(core.origin()));
        } catch (IOException error) {
            throw new IllegalStateException(error);
        }
        bridge.setWebViewClient(new RoomsClient());
        cover = LayoutInflater.from(Lang.dialog(this)).inflate(R.layout.offline, null);
        addContentView(cover, new ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        cover.findViewById(R.id.retry).setOnClickListener(view -> open(null));
        cover.findViewById(R.id.switch_core).setOnClickListener(view -> connect(false));
        cover.findViewById(R.id.edit).setOnClickListener(view -> connect(false));
        open(requestedRoom(getIntent()));
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override public void handleOnBackPressed() {
                if (ready && web.canGoBack()) web.goBack();
                else moveTaskToBack(true);
            }
        });
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] grants) {
        if (request == Alerts.REQUEST) Alerts.update(this);
        else super.onRequestPermissionsResult(request, permissions, grants);
    }

    /** Loads the page from the core. A null room keeps the one a failed attempt was heading for. */
    private void open(String room) {
        if (room != null) heading = room;
        problem = null;
        fetched = ready = false;
        show();
        bridge.getWebView().loadUrl(core.origin() + "/" + (heading == null ? "" : "?room=" + heading));
    }

    /** Covers the page while it loads or when it cannot load, so neither a blank nor a WebView error page shows. */
    private void show() {
        CoreInfo.Problem reason = problem;
        cover.setVisibility(ready ? View.GONE : View.VISIBLE);
        cover.findViewById(R.id.loading).setVisibility(reason == null ? View.VISIBLE : View.GONE);
        cover.findViewById(R.id.failed).setVisibility(reason == null ? View.GONE : View.VISIBLE);
        android.content.Context text = Lang.wrap(this);
        write(R.id.loading_text, text.getString(R.string.loading));
        write(R.id.retry, text.getString(R.string.retry));
        write(R.id.edit, text.getString(R.string.cores));
        write(R.id.switch_core, text.getString(R.string.cores));
        write(R.id.origin, core.origin());
        if (reason == null) return;
        write(R.id.reason, text.getString(reason.title));
        write(R.id.causes, text.getString(reason.text));
    }

    private void write(int view, String text) { ((TextView) cover.findViewById(view)).setText(text); }

    void connect(boolean denied) {
        if (opening) return;
        opening = true;
        startActivity(new Intent(this, ConnectActivity.class).putExtra("denied", denied));
    }

    @Override public void onResume() {
        super.onResume();
        front = this;
        opening = false;
        if (bridge != null && !initialized) {
            initialized = true;
            Alerts.init(this, core);
        }
        // Coming back from turning on Tailscale, for example.
        if (problem != null) open(null);
    }

    @Override public void onDestroy() {
        if (photos != null) photos.clear();
        super.onDestroy();
    }

    @Override public void onPause() {
        if (front == this) front = null;
        super.onPause();
    }

    /**
     * Whether the user has this room open on this phone right now. Asks the page, which knows what is on top. While it
     * draws a room just opened it can take over a second to answer. No answer within three, or a page without that function, counts as no: rather one alert too many than one missing.
     */
    static boolean viewing(String id, String room) {
        MainActivity page = front;
        if (page == null || page.core == null || !page.core.id().equals(id) || Looper.myLooper() == Looper.getMainLooper()) return false;
        ArrayBlockingQueue<String> answer = new ArrayBlockingQueue<>(1);
        page.runOnUiThread(() -> {
            if (front == page && page.ready)
                page.bridge.getWebView().evaluateJavascript("viewingRoom(" + JSONObject.quote(room) + ")", answer::offer);
            else answer.offer("false");
        });
        try {
            return "true".equals(answer.poll(3, TimeUnit.SECONDS)) && front == page;
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    void language(String lang) {
        Lang.save(this, core.origin(), "en".equals(lang));
    }

    private String requestedRoom(Intent intent) {
        String room = intent.getStringExtra("room");
        return core != null && core.id().equals(intent.getStringExtra("core")) &&
            room != null && room.matches("[RD][0-9]+|friends(?:#invite=[A-Za-z0-9_-]{1,4000}={0,2})?") ? room : null;
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        String room = requestedRoom(intent);
        // Capacitor also calls this while the app starts. load() then opens the room itself.
        if (cover == null || room == null) return;
        if (!ready) open(room);
        else bridge.getWebView().evaluateJavascript("openPushedRoom(" + JSONObject.quote(room) + ")", null);
    }

    /** Hands a one-time attachment link to the system download manager. The ticket in the path is the only credential. */
    private boolean download(Uri uri) {
        java.util.List<String> path = uri.getPathSegments();
        if (!uri.toString().startsWith(core.origin() + "/api/download/") || path.size() != 4) return false;
        // Before Android 10 the public folder needs a storage permission; the browser handles the link there.
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return false;
        try {
            getSystemService(DownloadManager.class).enqueue(new DownloadManager.Request(uri)
                .setTitle(path.get(3))
                .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, path.get(3)));
            Toast.makeText(this, Lang.wrap(this).getString(R.string.downloading), Toast.LENGTH_SHORT).show();
        } catch (RuntimeException error) {      // download manager disabled, or no storage
            Toast.makeText(this, Lang.wrap(this).getString(R.string.download_failed), Toast.LENGTH_LONG).show();
        }
        return true;
    }

    /** Reloading the page (new language, new version) also asks here. Only other addresses open in the browser. */
    static boolean page(String origin, Uri uri) {
        return uri.toString().startsWith(origin + "/") && "/".equals(uri.getPath());
    }

    private final class RoomsClient extends BridgeWebViewClient {
        RoomsClient() { super(MainActivity.this.bridge); }

        @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
            if (!req.isForMainFrame()) return false;
            Uri uri = req.getUrl();
            if (download(uri)) return true;
            if (page(core.origin(), uri)) return false;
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
            if (req.isForMainFrame() && page(core.origin(), uri)) return corePage();
            // Bundled: the page does not have to run a third-party script from a CDN next to the key.
            if ("/index.html".equals(path) || "/driver.css".equals(path) || "/driver.js.iife.js".equals(path))
                return super.shouldInterceptRequest(view, req);
            return req.isForMainFrame() ? blocked() : null;
        }

        /**
         * Always the core's current page. Fetching it here instead of in the WebView gives one place that checks the
         * certificate, the core's version and a dead connection before anything of it runs.
         */
        private WebResourceResponse corePage() {
            byte[] html = new byte[0];
            String policy = null;
            try {
                CoreInfo.Page page = CoreInfo.page(core.origin());
                html = page.html();
                policy = page.policy();
                problem = null;
                fetched = true;
                Lang.save(MainActivity.this, core.origin(), page.english());
            } catch (IOException error) {
                fetched = false;
                problem = CoreInfo.problem(error);
                runOnUiThread(() -> {
                    if (problem == null) return;
                    ready = false;
                    show();
                });
            }
            if (policy == null) policy = "script-src 'unsafe-inline' " + core.origin() + "/driver.js.iife.js; object-src 'none'; base-uri 'none'";
            return new WebResourceResponse("text/html", "UTF-8", 200, "OK",
                Map.of("Content-Security-Policy", policy, "Cache-Control", "no-store"), new ByteArrayInputStream(html));
        }

        @Override public void onPageCommitVisible(WebView view, String url) {
            super.onPageCommitVisible(view, url);
            if (!fetched || !page(core.origin(), Uri.parse(url))) return;
            ready = true;
            heading = null;
            show();
            // Until the first touch no view has the focus, and the page would think the user is looking elsewhere.
            view.requestFocus();
        }

        private WebResourceResponse blocked() {
            return new WebResourceResponse("text/plain", "UTF-8", 403, "Forbidden", null, null);
        }
    }
}
