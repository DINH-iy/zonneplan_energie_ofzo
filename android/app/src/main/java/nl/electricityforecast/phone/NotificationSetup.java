package nl.electricityforecast.phone;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

final class NotificationSetup {
    private static final int PICK_FIREBASE_CLIENT = 17;
    private static final int MAX_BYTES = 256 * 1024;
    private static final ExecutorService IMPORTS = Executors.newSingleThreadExecutor();

    static void pick(Activity activity) {
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType("*/*"); // Some Android file providers label JSON as a generic file.
        activity.startActivityForResult(pick, PICK_FIREBASE_CLIENT);
    }

    static boolean handleResult(Activity activity, int request, int result, Intent data) {
        if (request != PICK_FIREBASE_CLIENT) return false;
        if (result != Activity.RESULT_OK || data == null || data.getData() == null) return true;
        ForecastApplication app = (ForecastApplication) activity.getApplication();
        Uri file = data.getData();
        Handler main = new Handler(Looper.getMainLooper());
        IMPORTS.execute(() -> {
            try {
                FirebaseConfig config = FirebaseConfig.selectAndroidApp(read(app, file), app.getPackageName());
                main.post(() -> {
                    try {
                        app.setUpPush(config);
                        Toast.makeText(app, R.string.firebase_client_saved, Toast.LENGTH_LONG).show();
                    } catch (JSONException | IllegalArgumentException ex) {
                        Toast.makeText(app, R.string.firebase_client_invalid, Toast.LENGTH_LONG).show();
                    }
                });
            } catch (IOException | JSONException | SecurityException ex) {
                main.post(() -> Toast.makeText(app, R.string.firebase_client_invalid, Toast.LENGTH_LONG).show());
            }
        });
        return true;
    }

    private static JSONObject read(ForecastApplication app, Uri file) throws IOException, JSONException {
        try (InputStream input = app.getContentResolver().openInputStream(file)) {
            if (input == null) throw new IOException("File unavailable");
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            byte[] buffer = new byte[4096];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (output.size() + count > MAX_BYTES) throw new IOException("Config file too large");
                output.write(buffer, 0, count);
            }
            return new JSONObject(new String(output.toByteArray(), StandardCharsets.UTF_8));
        }
    }

    private NotificationSetup() { }
}
