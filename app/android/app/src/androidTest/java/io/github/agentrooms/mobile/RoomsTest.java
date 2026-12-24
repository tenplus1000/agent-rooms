package io.github.agentrooms.mobile;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.Instrumentation;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.res.Resources;
import android.net.Uri;
import android.service.notification.StatusBarNotification;
import androidx.test.core.app.ActivityScenario;
import android.widget.TextView;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.core.content.FileProvider;
import java.io.File;
import java.io.InputStream;
import java.nio.file.Files;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import org.junit.Test;
import org.junit.runner.RunWith;

import static org.junit.Assert.*;
import static org.junit.Assume.assumeTrue;

@RunWith(AndroidJUnit4.class)
public class RoomsTest {
    @Test public void onlySystemPhotoPickerNeedsSnapshots() {
        assertTrue(PhotoPickerClient.photo(Uri.parse("content://media/picker/0/photos/media/123")));
        assertTrue(PhotoPickerClient.photo(Uri.parse("content://media/picker_get_content/0/photos/media/123")));
        assertFalse(PhotoPickerClient.photo(Uri.parse("content://com.android.providers.media.documents/document/image:123")));
        assertFalse(PhotoPickerClient.photo(Uri.parse("content://media/external/images/media/123")));
        assertFalse(PhotoPickerClient.photo(Uri.parse("content://other/picker/0/photos/media/123")));
        assertFalse(PhotoPickerClient.photo(null));
    }

    @Test public void snapshotsKeepDistinctBytesAfterTheProviderChanges() throws Exception {
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        File dir = Files.createTempDirectory(app.getCacheDir().toPath(), "photo-test").toFile();
        try {
            File source = new File(dir, "sample.jpg");
            Uri uri = FileProvider.getUriForFile(app, app.getPackageName() + ".fileprovider", source);
            Uri[] pair = new Uri[2];
            for (int i = 0; i < pair.length; i++) {
                Files.write(source.toPath(), new byte[]{(byte) (10 + i)});
                pair[i] = PhotoPickerClient.snapshot(app, dir, uri);
            }
            assertTrue(source.delete());
            for (int i = 0; i < pair.length; i++) {
                assertEquals("image/jpeg", app.getContentResolver().getType(pair[i]));
                try (InputStream in = app.getContentResolver().openInputStream(pair[i])) {
                    assertEquals(10 + i, in.read());
                    assertEquals(-1, in.read());
                }
            }
        } finally {
            for (File file : dir.listFiles()) file.delete();
            dir.delete();
        }
    }

    @Test public void originIsHttpsRootOnly() {
        assertEquals("https://test.ts.net", CoreStore.origin("https://Test.ts.net:443/"));
        assertEquals("https://test.ts.net:9000", CoreStore.origin("https://test.ts.net:9000"));
        for (String url : new String[]{"http://host", "https://x@host/", "https://host/page",
                "https://host?key=abc", "https://host/#frag", "https://host:65536", "https://host:0"}) {
            assertThrows(IllegalArgumentException.class, () -> CoreStore.origin(url));
        }
    }

    @Test public void onlySecretTextIsMarkedSensitive() {
        android.content.ClipData secret = RoomsPlugin.clip("fake.secret", true), plain = RoomsPlugin.clip("hello", false);
        assertEquals("fake.secret", secret.getItemAt(0).getText().toString());
        assertTrue(secret.getDescription().getExtras().getBoolean("android.content.extra.IS_SENSITIVE"));
        assertNull(plain.getDescription().getExtras());
    }

    @Test public void otherAppsCanShareTextButNotReadTheClipboard() throws Exception {
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        android.content.pm.PackageManager packages = app.getPackageManager();
        android.content.ComponentName reads = new android.content.ComponentName(app, ToComputer.class);
        android.content.ComponentName shares = new android.content.ComponentName(app, ToComputer.class.getPackage().getName() + ".ShareToComputer");
        assertFalse(packages.getActivityInfo(reads, 0).exported);
        assertTrue(packages.getActivityInfo(shares, 0).exported);
        Intent text = new Intent(Intent.ACTION_SEND).setType("text/plain").setPackage(app.getPackageName());
        assertEquals(1, packages.queryIntentActivities(text, 0).size());
        assertEquals(shares.getClassName(), packages.resolveActivity(text, 0).activityInfo.name);
        assertTrue(packages.queryIntentActivities(text.setType("image/png"), 0).isEmpty());
    }

    // Same prepared emulator. Off means neither the button nor anything arriving.
    @Test public void clipboardSwitchChangesTheStatusButton() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        SharedPreferences prefs = Alerts.prefs(app);
        int mode = prefs.getInt("mode", 0);
        boolean on = Alerts.clipboard(app);
        try (ActivityScenario<MainActivity> visible = ActivityScenario.launch(MainActivity.class)) {
            prefs.edit().putInt("mode", 2).remove("clipboard").commit();
            assertTrue("On by default", Alerts.clipboard(app));
            app.stopService(new Intent(app, NotificationService.class));
            app.startForegroundService(new Intent(app, NotificationService.class));
            for (boolean wanted : new boolean[]{true, false, true}) {
                visible.onActivity(page -> Alerts.clipboard(page, wanted));
                Thread.sleep(1500);
                android.app.Notification.Action[] buttons = status(manager).getNotification().actions;
                assertEquals(wanted ? 1 : 0, buttons == null ? 0 : buttons.length);
            }
        } finally {
            prefs.edit().putInt("mode", mode).putBoolean("clipboard", on).commit();
            if (mode == 0) app.stopService(new Intent(app, NotificationService.class));
        }
    }

    @Test public void encryptedRoundTripInTestPackage() throws Exception {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        SharedPreferences sandbox = context.getSharedPreferences("test-connections", 0);
        CoreStore store = new CoreStore(sandbox);
        store.save(null, "https://example.org", "fake.secret");
        try {
            assertEquals("fake.secret", new CoreStore(sandbox).active().token());
            String stored = sandbox.getAll().toString();
            assertFalse(stored.contains("fake.secret"));
            assertFalse(stored.contains("example.org"));
        } finally {
            store.forget();
        }
        assertNull(store.active());
    }

    @Test public void addingACoreKeepsTheOldEncryptedRecord() throws Exception {
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        SharedPreferences sandbox = app.getSharedPreferences("test-multi", 0);
        CoreStore store = new CoreStore(sandbox);
        try {
            store.save(null, "https://a.example.org", "fake.first");
            String first = store.activeId();
            // Before multi-core the encrypted JSON had no name, and only the active pointer existed.
            sandbox.edit().remove("first").commit();
            String old = sandbox.getString("core." + first, "");
            assertEquals("a.example.org", store.active().name());
            Context zh = Lang.wrap(app, false);
            assertNull(CoreStore.notificationSource(store.all(), first).label(zh));
            String next = store.save(null, "https://b.example.org", "fake.second", "Cloud");
            assertEquals(2, store.all().size());
            assertEquals(old, sandbox.getString("core." + first, ""));
            assertEquals("Cloud", new CoreStore(sandbox).active().name());
            assertEquals("Cloud", CoreStore.notificationSource(store.all(), next).label(zh));
            assertEquals("核心 2", CoreStore.notificationSource(store.all(), first).label(zh));
            assertNotEquals(store.options(app, first), store.options(app, next));
            assertEquals(app.getSharedPreferences("notifications", 0), store.options(app, first));
            assertThrows(IllegalArgumentException.class, () ->
                store.save(null, "https://A.example.org:443/", "fake.third"));
            assertThrows(IllegalArgumentException.class, () ->
                store.save(first, "https://other.example.org", "fake.first"));
            store.save(first, store.get(first).origin(), "fake.first", "Offline rename");
            assertEquals(next, store.activeId());
            store.select(first);
            assertEquals("fake.first", store.active().token());
            store.save(first, store.active().origin(), "fake.changed", "Laptop");
            assertEquals("fake.changed", store.get(first).token());
            assertEquals("fake.second", store.get(next).token());
            for (String secret : new String[]{"fake.", "Cloud", "Laptop", "example.org"})
                assertFalse(sandbox.getAll().toString().contains(secret));
            store.forget(first);
            assertEquals(next, store.activeId());
            assertThrows(java.io.IOException.class, () -> store.select(first));
            assertNull(store.get(first));
            assertNull(CoreStore.notificationSource(store.all(), next).label(zh));
            store.forget(next);
            assertNull(store.active());
        } finally { sandbox.edit().clear().commit(); }
    }

    // A clean emulator with POST_NOTIFICATIONS granted. Both cores deliberately use the same tag and room.
    @Test public void sameRoomOnTwoCoresGetsSeparateAlerts() throws Exception {
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        CoreStore store = new CoreStore(app);
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        assumeTrue(store.activeId() == null && manager.areNotificationsEnabled());
        String first = store.save(null, "https://127.0.0.1:8", "fake.one", "");
        SharedPreferences original = Alerts.prefs(app);
        int mode = original.getInt("mode", 0);
        original.edit().putInt("mode", 1).commit();
        String second = null;
        try {
            assertTrue(alerted(manager, app, Map.of("room", "D1", "title", "Maple",
                "body", "Hello", "tag", "single", "device", first)));
            Notification single = null;
            for (StatusBarNotification item : manager.getActiveNotifications())
                if ((first + ":single").equals(item.getTag())) single = item.getNotification();
            assertNotNull(single);
            assertNull(single.extras.getCharSequence(Notification.EXTRA_SUB_TEXT));
            assertEquals("Maple", single.extras.getString(Notification.EXTRA_TITLE));
            assertEquals("Hello", single.extras.getString(Notification.EXTRA_TEXT));
            second = store.save(null, "https://127.0.0.1:9", "fake.two", "Two");
            Map<String, String> data = new HashMap<>(Map.of("room", "R1", "title", "Test",
                "body", "Hello", "tag", "same", "device", second));
            assertFalse(Alerts.show(app, data));
            data.put("device", first);
            assertTrue(Alerts.show(app, data));
            Alerts.prefs(app).edit().putInt("mode", 2).commit();
            data.put("device", second);
            assertTrue(Alerts.show(app, data));
            Map<String, android.app.Notification> alerts = new HashMap<>();
            for (int i = 0; i < 30 && alerts.size() < 2; i++) {
                Thread.sleep(100);
                for (StatusBarNotification item : manager.getActiveNotifications())
                    if (item.getTag() != null && item.getTag().endsWith(":same"))
                        alerts.put(item.getTag(), item.getNotification());
            }
            assertEquals(2, alerts.size());
            android.app.Notification a = alerts.get(first + ":same"), b = alerts.get(second + ":same");
            assertEquals(Alerts.NORMAL, a.getChannelId());
            assertEquals(Alerts.URGENT, b.getChannelId());
            assertNotEquals(a.contentIntent, b.contentIntent);
            assertEquals(Lang.wrap(app).getString(R.string.numbered_core, 1), a.extras.getString(Notification.EXTRA_SUB_TEXT));
            assertEquals("Two", b.extras.getString(Notification.EXTRA_SUB_TEXT));
            Alerts.prefs(app).edit().putInt("mode", 0).commit();
            assertFalse(Alerts.show(app, data));
            assertTrue(Alerts.enabled(app, first));
        } finally {
            manager.cancel(first + ":single", 1);
            manager.cancel(first + ":same", 1);
            if (second != null) {
                manager.cancel(second + ":same", 1);
                store.options(app, second).edit().clear().commit();
                store.forget(second);
            }
            original.edit().putInt("mode", mode).commit();
            store.forget(first);
        }
    }

    @Test public void onlyTheCorePageStaysInTheApp() {
        String origin = "https://test.ts.net";
        for (String url : new String[]{"/", "/?room=R1", "/#x"}) assertTrue(url, MainActivity.page(origin, Uri.parse(origin + url)));
        for (String url : new String[]{origin, origin + "/api/files/a", origin + ":8443/", origin + ".example.org/", "https://example.org/"})
            assertFalse(url, MainActivity.page(origin, Uri.parse(url)));
    }

    @Test public void saysWhatIsWrongWithTheCore() throws Exception {
        assertNull(CoreInfo.problem(200, "zh", String.valueOf(CoreInfo.API)));
        assertNull(CoreInfo.problem(200, "en", String.valueOf(CoreInfo.API + 5)));
        assertEquals(CoreInfo.Problem.OLD, CoreInfo.problem(200, "zh", null));
        assertEquals(CoreInfo.Problem.OLD, CoreInfo.problem(404, "zh", String.valueOf(CoreInfo.API - 1)));
        assertEquals(CoreInfo.Problem.DENIED, CoreInfo.problem(401, "zh", String.valueOf(CoreInfo.API)));
        assertEquals(CoreInfo.Problem.STOPPED, CoreInfo.problem(502, null, null));      // Tailscale is up, the core is not
        for (int code : new int[]{200, 301, 401, 404}) assertEquals(CoreInfo.Problem.NOT_CORE, CoreInfo.problem(code, null, null));
        assertEquals(CoreInfo.Problem.UNREACHABLE, CoreInfo.problem(new java.net.UnknownHostException()));
        assertEquals(CoreInfo.Problem.UNREACHABLE, CoreInfo.problem(new java.net.SocketTimeoutException()));
        assertEquals(CoreInfo.Problem.CERTIFICATE, CoreInfo.problem(new javax.net.ssl.SSLHandshakeException("")));
    }

    private static boolean shown(Activity page, int id) {
        android.view.View view = page.findViewById(id);
        return view != null && view.isShown();
    }

    // Uses the app's real connection slot, so it steps aside when someone is signed in.
    @Test public void withoutTheCoreItExplainsAndOffersRetryAndEdit() throws Exception {
        Instrumentation inst = InstrumentationRegistry.getInstrumentation();
        Context app = inst.getTargetContext();
        CoreStore store = new CoreStore(app);
        assumeTrue(store.active() == null);
        String origin = "https://127.0.0.1:9";      // nothing listens there
        SharedPreferences prefs = Alerts.prefs(app);
        try {
            store.save(null, origin, "fake.secret");
            prefs.edit().putBoolean("explained", true).commit();
            for (boolean english : new boolean[]{false, true}) {
                Lang.save(app, origin, english);
                Activity page = inst.startActivitySync(new Intent(app, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                for (int i = 0; i < 100 && !shown(page, R.id.retry); i++) Thread.sleep(100);
                assertTrue(shown(page, R.id.retry));
                assertTrue(shown(page, R.id.edit));
                assertEquals(english ? "Cannot reach the core" : "連不上核心",
                    ((TextView) page.findViewById(R.id.reason)).getText().toString());
                assertEquals(origin, ((TextView) page.findViewById(R.id.origin)).getText().toString());
                inst.runOnMainSync(() -> page.findViewById(R.id.retry).performClick());
                for (int i = 0; i < 100 && !shown(page, R.id.retry); i++) Thread.sleep(100);
                assertTrue("Still offline after a retry", shown(page, R.id.retry));
                inst.runOnMainSync(page::finish);
            }
        } finally {
            store.forget();
            Lang.prefs(app).edit().remove(origin).commit();
            prefs.edit().remove("explained").commit();
        }
    }

    @Test public void anyChinesePhoneGetsChineseBeforeSignIn() {
        for (String tag : new String[]{"zh-Hant-TW", "zh-TW", "zh-HK", "zh-CN", "zh-Hans-CN", "zh", "yue-Hant-HK"})
            assertFalse(tag, Lang.phoneEnglish(Locale.forLanguageTag(tag)));
        for (String tag : new String[]{"en-US", "en-GB", "ja-JP", "de", "ar-EG"})
            assertTrue(tag, Lang.phoneEnglish(Locale.forLanguageTag(tag)));
    }

    // Uses the app's real connection slot, so it steps aside when someone is signed in.
    @Test public void nativeTextFollowsTheCore() throws Exception {
        Instrumentation inst = InstrumentationRegistry.getInstrumentation();
        Context app = inst.getTargetContext();
        CoreStore store = new CoreStore(app);
        assumeTrue(store.active() == null);
        String origin = "https://language.example.org";
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        try {
            boolean phone = Lang.phoneEnglish(Resources.getSystem().getConfiguration().getLocales().get(0));
            assertEquals(phone, Lang.english(app));
            store.save(null, origin, "fake.secret");
            assertEquals("A core whose language is not known yet", phone, Lang.english(app));
            Lang.save(app, origin, true);
            Alerts.statusChannel(app);
            for (boolean english : new boolean[]{true, false, true}) {
                Lang.save(app, origin, english);
                assertEquals(english, Lang.english(app));
                Context text = Lang.wrap(app);
                assertEquals(english ? "Connection and notifications" : "連線與通知", text.getString(R.string.options));
                assertEquals(english ? "Cancel" : "取消", text.getString(android.R.string.cancel));
                assertEquals(app.getResources().getConfiguration().fontScale,
                    text.getResources().getConfiguration().fontScale, 0);
                assertEquals(english ? "General" : "一般", manager.getNotificationChannel(Alerts.NORMAL).getName());
                assertEquals(english ? "Heads-up (urgent)" : "跳出式（緊急）",
                    manager.getNotificationChannel(Alerts.URGENT).getName());
                assertEquals(english ? "Persistent connection" : "常駐連線",
                    manager.getNotificationChannel(Alerts.STATUS).getName());
                Activity page = inst.startActivitySync(new Intent(app, ConnectActivity.class)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                assertEquals(english ? "Connect" : "連線",
                    ((TextView) page.findViewById(R.id.connect)).getText().toString());
                inst.runOnMainSync(page::finish);
            }
        } finally {
            store.forget();
            Lang.prefs(app).edit().remove(origin).commit();
            manager.deleteNotificationChannel(Alerts.STATUS);
        }
    }

    // Only on an explicitly prepared emulator with a disposable test core.
    @Test public void localNotificationChannelsAndTap() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        assertTrue(manager.areNotificationsEnabled());
        CoreStore.Core core = new CoreStore(app).active();
        assertNotNull(core);
        Map<String, String> data = new HashMap<>();
        data.put("room", "R1");
        data.put("title", "Test alert");
        data.put("body", "Maple");
        data.put("tag", "test-alert");
        data.put("device", core.id());
        SharedPreferences prefs = Alerts.prefs(app);
        int original = prefs.getInt("mode", 0);
        try {
            for (int mode : new int[]{1, 2}) {
                prefs.edit().putInt("mode", mode).commit();
                Alerts.show(app, data);
                String channel = mode == 1 ? "rooms.general" : "rooms.urgent";
                StatusBarNotification found = null;
                for (int i = 0; i < 30 && found == null; i++) {
                    Thread.sleep(100);
                    for (StatusBarNotification n : manager.getActiveNotifications()) {
                        if ((core.id() + ":test-alert").equals(n.getTag()) && channel.equals(n.getNotification().getChannelId())) found = n;
                    }
                }
                assertNotNull(found);
                assertEquals(mode == 1 ? NotificationManager.IMPORTANCE_DEFAULT : NotificationManager.IMPORTANCE_HIGH,
                    manager.getNotificationChannel(channel).getImportance());
                if (mode == 2) {
                    prefs.edit().putInt("mode", 0).commit();
                    Instrumentation inst = InstrumentationRegistry.getInstrumentation();
                    Instrumentation.ActivityMonitor monitor = inst.addMonitor(MainActivity.class.getName(), null, false);
                    found.getNotification().contentIntent.send();
                    MainActivity opened = (MainActivity) inst.waitForMonitorWithTimeout(monitor, 8000);
                    assertNotNull(opened);
                    ArrayBlockingQueue<String> result = new ArrayBlockingQueue<>(1);
                    for (int i = 0; i < 40; i++) {
                        inst.runOnMainSync(() -> opened.getBridge().getWebView().evaluateJavascript(
                            "!!document.querySelector('[data-win=R1]')", result::offer));
                        if ("true".equals(result.poll(1, TimeUnit.SECONDS))) break;
                        if (i == 39) fail("Room R1 did not open");
                        Thread.sleep(250);
                    }
                }
                manager.cancel(core.id() + ":test-alert", 1);
            }
        } finally {
            prefs.edit().putInt("mode", original).commit();
        }
    }

    private static String state(MainActivity page) throws Exception {
        String[] view = new String[1];
        InstrumentationRegistry.getInstrumentation().runOnMainSync(() -> view[0] = page.getLifecycle().getCurrentState()
            + " window=" + page.hasWindowFocus() + " web=" + page.getBridge().getWebView().hasFocus()
            + " on=" + page.getCurrentFocus() + " covered=" + shown(page, R.id.origin) + shown(page, R.id.loading));
        return view[0] + " page=" + js(page, "[typeof chatId === 'undefined' ? '-' : chatId, document.visibilityState, document.hasFocus()].join()");
    }

    private static boolean alerted(NotificationManager manager, Context app, Map<String, String> data) throws Exception {
        manager.cancel(data.get("device") + ":" + data.get("tag"), 1);
        Alerts.show(app, data);
        for (int i = 0; i < 15; i++) {
            Thread.sleep(100);
            for (StatusBarNotification n : manager.getActiveNotifications()) if ((data.get("device") + ":" + data.get("tag")).equals(n.getTag())) return true;
        }
        return false;
    }

    // Same prepared emulator.
    @Test public void messageTextShowsOnlyWhenChosen() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        SharedPreferences prefs = Alerts.prefs(app);
        int mode = prefs.getInt("mode", 0);
        boolean text = Alerts.text(app);
        try {
            for (boolean wanted : new boolean[]{false, true}) {
                prefs.edit().putInt("mode", 1).putBoolean("text", wanted).commit();
                manager.cancel(new CoreStore(app).activeId() + ":test-text", 1);
                assertTrue(Alerts.show(app, new HashMap<>(Map.of("title", "Maple", "body", "Maple is talking to you", "text",
                    "The build is done", "tag", "test-text", "room", "D1", "device", new CoreStore(app).active().id()))));
                Thread.sleep(500);
                String seen = null;
                for (StatusBarNotification n : manager.getActiveNotifications())
                    if ((new CoreStore(app).activeId() + ":test-text").equals(n.getTag())) seen = n.getNotification().extras.getString(android.app.Notification.EXTRA_TEXT);
                assertEquals(wanted ? "The build is done" : "Maple is talking to you", seen);
            }
        } finally {
            manager.cancel(new CoreStore(app).activeId() + ":test-text", 1);
            prefs.edit().putInt("mode", mode).putBoolean("text", text).commit();
        }
    }

    // Same prepared emulator. Four alerts without a group are what makes Android bundle them.
    @Test public void conversationsCanKeepTheirAlertsApart() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        SharedPreferences prefs = Alerts.prefs(app);
        int mode = prefs.getInt("mode", 0);
        boolean apart = Alerts.apart(app);
        String[] rooms = {"D1", "D2", "R1", "R2", "R3"};
        try {
            for (boolean wanted : new boolean[]{false, true}) {
                prefs.edit().putInt("mode", 1).putBoolean("apart", wanted).commit();
                for (String room : rooms) {
                    manager.cancel(new CoreStore(app).activeId() + ":test-" + room, 1);
                    assertTrue(Alerts.show(app, new HashMap<>(Map.of("title", room, "body", "Maple", "tag", "test-" + room,
                        "room", room, "device", new CoreStore(app).active().id()))));
                }
                Thread.sleep(2000);
                java.util.Set<String> groups = new java.util.HashSet<>();
                int found = 0;
                for (StatusBarNotification n : manager.getActiveNotifications())
                    if (n.getTag() != null && n.getTag().startsWith(new CoreStore(app).activeId() + ":test-")) {
                        found++;
                        groups.add(n.getGroupKey());
                    }
                assertEquals(rooms.length, found);
                assertEquals(wanted ? rooms.length : 1, groups.size());
            }
        } finally {
            for (String room : rooms) manager.cancel(new CoreStore(app).activeId() + ":test-" + room, 1);
            SharedPreferences.Editor back = prefs.edit().putInt("mode", mode);
            (apart ? back.putBoolean("apart", true) : back.remove("apart")).commit();
        }
    }

    // Same prepared emulator, with rooms R1 and R2.
    @Test public void noAlertForTheRoomOnScreen() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        SharedPreferences prefs = Alerts.prefs(app);
        int mode = prefs.getInt("mode", 0);
        Map<String, String> data = new HashMap<>();
        data.put("title", "Test alert");
        data.put("body", "Maple");
        data.put("tag", "test-viewing");
        data.put("device", new CoreStore(app).active().id());
        try (ActivityScenario<MainActivity> visible = ActivityScenario.launch(MainActivity.class)) {
            prefs.edit().putInt("mode", 1).commit();
            MainActivity[] found = new MainActivity[1];
            visible.onActivity(activity -> found[0] = activity);
            for (int i = 0; i < 100 && !"true".equals(js(found[0], "typeof S === 'object' && !!S.ov")); i++) Thread.sleep(200);
            js(found[0], "openWin('R1'); 0");
            for (int i = 0; i < 50 && !"true".equals(js(found[0], "chatId === 'R1' && document.hasFocus()")); i++) Thread.sleep(100);
            data.put("room", "R1");
            assertFalse("The room on screen: " + state(found[0]), alerted(manager, app, data));
            data.put("room", "R2");
            assertTrue("Another room", alerted(manager, app, data));
            data.put("room", "R1");
            js(found[0], "closeWin('R1'); 0");
            assertTrue("Back on the map", alerted(manager, app, data));
            js(found[0], "openWin('R1'); 0");
            Thread.sleep(1000);
            assertFalse("Opened again", alerted(manager, app, data));
            visible.moveToState(androidx.lifecycle.Lifecycle.State.CREATED);
            assertTrue("App in the background", alerted(manager, app, data));
        } finally {
            manager.cancel(new CoreStore(app).activeId() + ":test-viewing", 1);
            prefs.edit().putInt("mode", mode).commit();
        }
    }

    private static String js(MainActivity page, String script) throws Exception {
        ArrayBlockingQueue<String> result = new ArrayBlockingQueue<>(1);
        InstrumentationRegistry.getInstrumentation().runOnMainSync(() ->
            page.getBridge().getWebView().evaluateJavascript(script, result::offer));
        return result.poll(10, TimeUnit.SECONDS);
    }

    /** The value a promise settles to, as text, or "no answer". */
    private static String settled(MainActivity page, String promise) throws Exception {
        js(page, "window.testResult = null; Promise.race([" + promise + ", new Promise(r => setTimeout(r, 4000, 'no answer'))])"
            + ".then(r => { testResult = String(r); }, e => { testResult = e.name; }); 0");
        for (int i = 0; i < 60; i++) {
            String value = js(page, "testResult");
            if (!"null".equals(value)) return value.replace("\"", "");
            Thread.sleep(100);
        }
        return "never settled";
    }

    // Same prepared emulator. Pass "-e other https://…" for a second HTTPS site whose page posts what it can see to its parent:
    // <script>parent.postMessage([typeof roomsAndroid, typeof Capacitor, typeof androidBridge].join(), "*")</script>
    @Test public void theKeyAndTheAppStayWithTheCore() throws Exception {
        String other = InstrumentationRegistry.getArguments().getString("other");
        assumeTrue(other != null);
        try (ActivityScenario<MainActivity> visible = ActivityScenario.launch(MainActivity.class)) {
            MainActivity[] found = new MainActivity[1];
            visible.onActivity(activity -> found[0] = activity);
            MainActivity page = found[0];
            for (int i = 0; i < 100 && !"true".equals(js(page, "typeof S === 'object' && !!S.ov")); i++) Thread.sleep(200);
            String fetch = "fetch(%s, { headers: { Authorization: 'Bearer ' + roomsAndroid.marker } }).then(r => r.status)";
            assertEquals("200", settled(page, String.format(fetch, "'/api/push'")));
            assertEquals("TypeError", settled(page, String.format(fetch, "'" + other + "/api/push'")));
            assertEquals(String.valueOf(RoomsPlugin.VERSION), js(page, "roomsAndroid.version"));
            assertEquals("false", js(page, "document.documentElement.innerHTML.includes(" +
                org.json.JSONObject.quote(new CoreStore(page).active().token()) + ")"));
            assertEquals("undefined,undefined,undefined", settled(page, "new Promise(r => { onmessage = e => r(e.data);" +
                "const f = document.createElement('iframe'); f.src = '" + other + "/'; document.body.append(f); })"));
            assertEquals("undefined", settled(page, "Capacitor.nativePromise('Rooms', 'copy', { text: 'x' })"));
            assertEquals("no answer", settled(page, "Capacitor.nativePromise('CapacitorHttp', 'request', { url: '" + other + "/', method: 'GET' })"));
            assertEquals("no answer", settled(page, "Capacitor.nativePromise('WebView', 'getServerBasePath', {})"));
        }
    }

    private static boolean keyboard(Activity page) {
        WindowInsetsCompat now = ViewCompat.getRootWindowInsets(page.getWindow().getDecorView());
        return now != null && now.isVisible(WindowInsetsCompat.Type.ime());
    }

    /**
     * Pixels: above the WebView to the status bar, below it to the keyboard (or the navigation bar without one),
     * and from the bottom of what the page can see to that same edge.
     */
    private static int[] gaps(MainActivity page) throws Exception {
        float seen = Float.parseFloat(js(page, "(visualViewport.offsetTop + visualViewport.height) * devicePixelRatio"));
        int[] result = new int[3];
        InstrumentationRegistry.getInstrumentation().runOnMainSync(() -> {
            android.view.View root = page.getWindow().getDecorView(), web = page.getBridge().getWebView();
            Insets covered = ViewCompat.getRootWindowInsets(root).getInsets(
                WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.ime());
            int[] at = new int[2];
            web.getLocationInWindow(at);
            int free = root.getHeight() - covered.bottom - at[1];
            result[0] = at[1] - covered.top;
            result[1] = free - web.getHeight();
            result[2] = free - Math.round(seen);
        });
        return result;
    }

    private static void fits(String when, MainActivity page) throws Exception {
        int[] now = gaps(page);
        for (int i = 0, same = 0; i < 50 && same < 5; i++) {      // until the keyboard animation is over
            Thread.sleep(200);
            int[] next = gaps(page);
            same = java.util.Arrays.equals(now, next) ? same + 1 : 0;
            now = next;
        }
        for (int gap : now) assertEquals(when + ", empty pixels [above the WebView, below it, below the page]: "
            + java.util.Arrays.toString(now), 0, gap, 3);      // 3: one CSS pixel
    }

    // Uses the app's real connection slot, so it steps aside when someone is signed in. Needs an on-screen keyboard.
    @Test public void thePageEndsAtTheKeyboard() throws Exception {
        Instrumentation inst = InstrumentationRegistry.getInstrumentation();
        Context app = inst.getTargetContext();
        CoreStore store = new CoreStore(app);
        assumeTrue(store.active() == null);
        SharedPreferences prefs = Alerts.prefs(app);
        try {
            store.save(null, "https://127.0.0.1:9", "fake.secret");      // nothing listens there
            prefs.edit().putBoolean("explained", true).commit();
            MainActivity page = (MainActivity) inst.startActivitySync(
                new Intent(app, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            for (int i = 0; i < 100 && !shown(page, R.id.retry); i++) Thread.sleep(100);
            android.webkit.WebView web = page.getBridge().getWebView();
            inst.runOnMainSync(() -> web.loadDataWithBaseURL("https://127.0.0.1:9/", "<!doctype html>" +
                "<meta name=viewport content='width=device-width, initial-scale=1'><input id=box>", "text/html", "UTF-8", null));
            for (int i = 0; i < 100 && !"true".equals(js(page, "!!document.getElementById('box')")); i++) Thread.sleep(100);
            fits("Without a keyboard", page);
            for (int round = 1; round <= 2; round++) {
                js(page, "document.getElementById('box').focus()");
                for (int i = 0; i < 50 && !keyboard(page); i++) {
                    inst.runOnMainSync(() -> {
                        web.requestFocus();
                        page.getSystemService(android.view.inputmethod.InputMethodManager.class).showSoftInput(web, 0);
                    });
                    Thread.sleep(200);
                }
                assertTrue("No on-screen keyboard", keyboard(page));
                fits("With the keyboard up, round " + round, page);
                inst.runOnMainSync(() -> new WindowInsetsControllerCompat(page.getWindow(), web).hide(WindowInsetsCompat.Type.ime()));
                for (int i = 0; i < 50 && keyboard(page); i++) Thread.sleep(100);
                fits("After the keyboard closed, round " + round, page);
            }
            inst.runOnMainSync(page::finish);
        } finally {
            store.forget();
            prefs.edit().remove("explained").commit();
        }
    }

    private static StatusBarNotification status(NotificationManager manager) throws InterruptedException {
        for (int i = 0; i < 150; i++) {        // Android may hold back a new foreground service notification for 10 s.
            for (StatusBarNotification n : manager.getActiveNotifications()) if (n.getId() == 117) return n;
            Thread.sleep(100);
        }
        fail("No connection status");
        return null;
    }

    // Same prepared emulator. Posting the status again would bring it back after the user swiped it away.
    @Test public void reconnectLeavesTheStatusAlone() throws Exception {
        assumeTrue("yes".equals(InstrumentationRegistry.getArguments().getString("testAlerts")));
        Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        SharedPreferences prefs = Alerts.prefs(app);
        int mode = prefs.getInt("mode", 0), minutes = prefs.getInt("minutes", 2);
        Intent service = new Intent(app, NotificationService.class);
        try (ActivityScenario<MainActivity> visible = ActivityScenario.launch(MainActivity.class)) {
            app.stopService(service);
            prefs.edit().putInt("mode", 2).putInt("minutes", 1).commit();
            app.startForegroundService(service);
            long posted = status(manager).getPostTime();
            Thread.sleep(3000);
            posted = Math.max(posted, status(manager).getPostTime());
            prefs.edit().putInt("minutes", 3).commit();
            app.startForegroundService(service);        // opens a new connection
            Thread.sleep(3000);
            assertEquals(posted, status(manager).getPostTime());
        } finally {
            app.stopService(service);
            prefs.edit().putInt("mode", mode).putInt("minutes", minutes).commit();
        }
    }
}
