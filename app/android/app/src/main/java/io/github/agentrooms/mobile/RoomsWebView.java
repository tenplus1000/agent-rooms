package io.github.agentrooms.mobile;

import android.content.ClipDescription;
import android.content.Context;
import android.os.Bundle;
import android.util.AttributeSet;
import android.util.Base64;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.widget.Toast;
import androidx.core.view.inputmethod.EditorInfoCompat;
import androidx.core.view.inputmethod.InputConnectionCompat;
import androidx.core.view.inputmethod.InputContentInfoCompat;
import com.getcapacitor.CapacitorWebView;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import org.json.JSONObject;

/**
 * Lets the keyboard insert images: the last screenshot, the clipboard, stickers. A keyboard only offers them to a field
 * that says it takes images, which WebView never says for a textarea. The page gets the bytes in keyboardImage().
 */
public final class RoomsWebView extends CapacitorWebView {
    private static final String[] TYPES = {"image/*"};
    private static final int LIMIT = 25 << 20;

    public RoomsWebView(Context context, AttributeSet attrs) { super(context, attrs); }

    @Override public InputConnection onCreateInputConnection(EditorInfo info) {
        InputConnection input = super.onCreateInputConnection(info);
        if (input == null || (info.inputType & EditorInfo.TYPE_MASK_CLASS) != EditorInfo.TYPE_CLASS_TEXT ||
            (info.inputType & EditorInfo.TYPE_TEXT_FLAG_MULTI_LINE) == 0) return input;    // keys and passwords are single-line
        EditorInfoCompat.setContentMimeTypes(info, TYPES);
        return InputConnectionCompat.createWrapper(input, info, this::insert);
    }

    private boolean insert(InputContentInfoCompat content, int flags, Bundle options) {
        ClipDescription about = content.getDescription();
        if (!about.hasMimeType("image/*")) return false;
        boolean ask = (flags & InputConnectionCompat.INPUT_CONTENT_GRANT_READ_URI_PERMISSION) != 0;
        String type = about.getMimeType(0);
        new Thread(() -> {
            try {
                if (ask) content.requestPermission();
                String script = "keyboardImage(" + JSONObject.quote(type) + ",'" + read(content) + "')";
                post(() -> evaluateJavascript(script, null));
            } catch (IOException | RuntimeException error) {      // the keyboard withdrew the image, or it is too large
                post(() -> Toast.makeText(getContext(), Lang.wrap(getContext()).getString(R.string.image_failed), Toast.LENGTH_LONG).show());
            } finally {
                if (ask) content.releasePermission();
            }
        }).start();
        return true;
    }

    private String read(InputContentInfoCompat content) throws IOException {
        try (InputStream in = getContext().getContentResolver().openInputStream(content.getContentUri())) {
            if (in == null) throw new IOException();
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] part = new byte[65536];
            for (int n; (n = in.read(part)) > 0; ) {
                out.write(part, 0, n);
                if (out.size() > LIMIT) throw new IOException();
            }
            return Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
        }
    }
}
