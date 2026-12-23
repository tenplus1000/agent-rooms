package io.github.agentrooms.mobile;

import android.app.NotificationManager;
import android.app.Instrumentation;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import android.content.Context;
import android.content.SharedPreferences;
import android.service.notification.StatusBarNotification;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import java.util.HashMap;
import java.util.Map;
import org.junit.Test;
import org.junit.runner.RunWith;

import static org.junit.Assert.*;
import static org.junit.Assume.assumeTrue;

@RunWith(AndroidJUnit4.class)
public class RoomsTest {
    @Test public void originIsHttpsRootOnly() {
        assertEquals("https://test.ts.net", CoreStore.origin("https://Test.ts.net:443/"));
        assertEquals("https://test.ts.net:9000", CoreStore.origin("https://test.ts.net:9000"));
        for (String url : new String[]{"http://host", "https://x@host/", "https://host/page",
                "https://host?key=abc", "https://host/#frag", "https://host:65536", "https://host:0"}) {
            assertThrows(IllegalArgumentException.class, () -> CoreStore.origin(url));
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
        SharedPreferences prefs = app.getSharedPreferences("notifications", 0);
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
                        if ("test-alert".equals(n.getTag()) && channel.equals(n.getNotification().getChannelId())) found = n;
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
                manager.cancel("test-alert", 1);
            }
        } finally {
            prefs.edit().putInt("mode", original).commit();
        }
    }
}
