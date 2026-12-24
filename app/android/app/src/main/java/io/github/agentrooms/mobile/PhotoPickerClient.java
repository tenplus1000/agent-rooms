package io.github.agentrooms.mobile;

import android.content.ContentResolver;
import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.webkit.MimeTypeMap;
import android.webkit.ValueCallback;
import android.webkit.WebView;
import android.widget.Toast;
import androidx.core.content.FileProvider;
import com.getcapacitor.Bridge;
import com.getcapacitor.BridgeWebChromeClient;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;

/** WebView can reject a Photo Picker URI as ERR_UPLOAD_FILE_CHANGED between selection, preview and upload.
 * Give it a stable snapshot of each such URI. Keep the normal DocumentsUI path for arbitrary files. */
final class PhotoPickerClient extends BridgeWebChromeClient {
    private static final Executor IO = Executors.newSingleThreadExecutor();
    private final MainActivity activity;
    private final File directory;

    PhotoPickerClient(Bridge bridge, MainActivity activity) {
        super(bridge);
        this.activity = activity;
        directory = new File(activity.getCacheDir(), "picked-photos");
        clear();  // Also discard drafts left behind when Android killed the previous process.
    }

    // The singleTask activity owns all drafts. Don't discard one room's photos when picking for another.
    void clear() {
        IO.execute(() -> {
            File[] files = directory.listFiles();
            if (files != null) for (File file : files) file.delete();
        });
    }

    static boolean photo(Uri uri) {
        if (uri == null || !"content".equals(uri.getScheme()) || !MediaStore.AUTHORITY.equals(uri.getAuthority())) return false;
        String path = uri.getPath();
        return path != null && (path.startsWith("/picker/") || path.startsWith("/picker_get_content/"));
    }

    @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
        return super.onShowFileChooser(view, uris -> {
            if (uris != null) for (Uri uri : uris) {
                if (photo(uri)) {
                    IO.execute(() -> prepare(uris, callback));
                    return;
                }
            }
            callback.onReceiveValue(uris);
        }, params);
    }

    private void prepare(Uri[] uris, ValueCallback<Uri[]> callback) {
        try {
            for (int i = 0; i < uris.length; i++) {
                if (photo(uris[i])) uris[i] = snapshot(activity, directory, uris[i]);
            }
            activity.runOnUiThread(() -> callback.onReceiveValue(activity.isDestroyed() ? null : uris));
        } catch (IOException | RuntimeException error) {
            activity.runOnUiThread(() -> {
                callback.onReceiveValue(null);
                if (!activity.isDestroyed()) Toast.makeText(activity, Lang.wrap(activity).getString(R.string.photos_failed),
                    Toast.LENGTH_LONG).show();
            });
        }
    }

    static Uri snapshot(Context context, File directory, Uri uri) throws IOException {
        ContentResolver resolver = context.getContentResolver();
        String name = null;
        try (Cursor cursor = resolver.query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst()) name = cursor.getString(0);
        }
        String ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(resolver.getType(uri));
        Files.createDirectories(directory.toPath());
        File copy = File.createTempFile("photo-", ext == null ? ".tmp" : "." + ext, directory);
        try (InputStream in = resolver.openInputStream(uri)) {
            if (in == null || Files.copy(in, copy.toPath(), StandardCopyOption.REPLACE_EXISTING) == 0) throw new IOException();
            return FileProvider.getUriForFile(context, context.getPackageName() + ".fileprovider", copy,
                name == null ? copy.getName() : name);
        } catch (IOException | RuntimeException error) {
            copy.delete();
            throw error;
        }
    }
}
