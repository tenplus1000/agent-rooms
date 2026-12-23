package io.github.agentrooms.mobile;

import android.app.Activity;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.res.Configuration;
import android.content.res.Resources;
import android.view.ContextThemeWrapper;
import java.util.Locale;

/**
 * Native text follows the connected core, like its pages. Until a core is known it follows the phone:
 * any Chinese becomes Traditional Chinese (the only Chinese here), everything else English.
 */
final class Lang {
    private static final Locale CHINESE = Locale.forLanguageTag("zh-Hant-TW");

    /** One boolean per core origin: true is English. */
    static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("display", Context.MODE_PRIVATE);
    }

    static void save(Context context, String origin, boolean english) {
        if (prefs(context).contains(origin) && prefs(context).getBoolean(origin, false) == english) return;
        prefs(context).edit().putBoolean(origin, english).apply();
        Alerts.channels(context);
    }

    static boolean phoneEnglish(Locale phone) {
        return !phone.getLanguage().equals("zh") && !phone.getLanguage().equals("yue");
    }

    static boolean english(Context context) {
        try {
            CoreStore.Core core = new CoreStore(context).active();
            if (core != null && prefs(context).contains(core.origin()))
                return prefs(context).getBoolean(core.origin(), false);
        } catch (Exception ignored) { /* The key cannot be read, so the core is unknown. */ }
        return phoneEnglish(Resources.getSystem().getConfiguration().getLocales().get(0));
    }

    private static Configuration locale(boolean english) {
        Configuration only = new Configuration();
        only.fontScale = 0; // Unset, or it would override the phone's text size.
        only.setLocale(english ? Locale.ENGLISH : CHINESE);
        return only;
    }

    static Context wrap(Context context, boolean english) {
        return context.createConfigurationContext(locale(english));
    }

    static Context wrap(Context context) {
        return wrap(context, english(context));
    }

    /** For dialogs, which also need the activity's window. */
    static Context dialog(Activity activity) {
        ContextThemeWrapper context = new ContextThemeWrapper(activity, R.style.AppTheme_NoActionBar);
        context.applyOverrideConfiguration(locale(english(activity)));
        return context;
    }
}
