package nl.electricityforecast.phone;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.provider.DocumentsContract;
import android.text.InputFilter;
import android.text.InputType;
import android.text.method.PasswordTransformationMethod;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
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
        new AlertDialog.Builder(activity).setTitle(R.string.setup_notifications)
                .setMessage(R.string.firebase_client_prompt)
                .setPositiveButton(R.string.firebase_choose_file, (dialog, button) -> chooseFile(activity))
                .setNeutralButton(R.string.firebase_paste_json, (dialog, button) -> pasteJson(activity))
                .setNegativeButton(android.R.string.cancel, null)
                .show();
    }

    private static void chooseFile(Activity activity) {
        // Downloads is a hint. The system can open another provider if this one is unavailable.
        Uri downloads = DocumentsContract.buildDocumentUri("com.android.providers.downloads.documents", "downloads");
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType("*/*") // Android providers may label JSON as a generic file.
                .putExtra(DocumentsContract.EXTRA_INITIAL_URI, downloads);
        try {
            activity.startActivityForResult(pick, PICK_FIREBASE_CLIENT);
        } catch (ActivityNotFoundException | SecurityException ex) {
            showMessage(activity, R.string.firebase_picker_unavailable);
            pasteJson(activity);
        }
    }

    private static void pasteJson(Activity activity) {
        ForecastApplication app = (ForecastApplication) activity.getApplication();
        EditText field = new EditText(activity);
        field.setHint(R.string.firebase_json_field);
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        field.setTransformationMethod(PasswordTransformationMethod.getInstance());
        field.setImeOptions(EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING | EditorInfo.IME_FLAG_NO_EXTRACT_UI);
        field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        field.setSaveEnabled(false);
        // A character beyond the limit represents overflow; count the actual UTF-8 bytes before parsing.
        field.setFilters(new InputFilter[]{new InputFilter.LengthFilter(MAX_BYTES + 1)});
        FrameLayout content = new FrameLayout(activity);
        int inset = Math.round(24 * activity.getResources().getDisplayMetrics().density);
        content.setPadding(inset, 0, inset, 0);
        content.addView(field, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT));

        AlertDialog dialog = new AlertDialog.Builder(activity).setTitle(R.string.firebase_paste_json)
                .setMessage(R.string.firebase_paste_help).setView(content)
                .setPositiveButton(R.string.firebase_import, null)
                .setNegativeButton(android.R.string.cancel, null).create();
        dialog.setOnDismissListener(ignored -> field.getText().clear());
        dialog.show();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(button -> {
            byte[] data = field.getText().toString().getBytes(StandardCharsets.UTF_8);
            try {
                save(app, parse(app, data));
                dialog.dismiss();
            } catch (ConfigTooLarge ex) {
                field.getText().clear();
                field.setError(activity.getString(R.string.firebase_client_too_large));
            } catch (JSONException | IllegalArgumentException ex) {
                field.getText().clear();
                field.setError(activity.getString(R.string.firebase_client_invalid));
            }
        });
    }

    static boolean handleResult(Activity activity, int request, int result, Intent data) {
        if (request != PICK_FIREBASE_CLIENT) return false;
        if (result != Activity.RESULT_OK || data == null || data.getData() == null) return true;
        ForecastApplication app = (ForecastApplication) activity.getApplication();
        Uri file = data.getData();
        Handler main = new Handler(Looper.getMainLooper());
        IMPORTS.execute(() -> {
            try {
                FirebaseConfig config = parse(app, read(app, file));
                main.post(() -> {
                    try {
                        save(app, config);
                    } catch (JSONException | IllegalArgumentException ex) {
                        showMessage(app, R.string.firebase_client_invalid);
                    }
                });
            } catch (ConfigTooLarge ex) {
                main.post(() -> showMessage(app, R.string.firebase_client_too_large));
            } catch (IOException | SecurityException ex) {
                main.post(() -> showMessage(app, R.string.firebase_client_unreadable));
            } catch (JSONException | IllegalArgumentException ex) {
                main.post(() -> showMessage(app, R.string.firebase_client_invalid));
            }
        });
        return true;
    }

    private static byte[] read(ForecastApplication app, Uri file) throws IOException {
        try (InputStream input = app.getContentResolver().openInputStream(file)) {
            if (input == null) throw new IOException("File unavailable");
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            byte[] buffer = new byte[4096];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (output.size() + count > MAX_BYTES) throw new ConfigTooLarge();
                output.write(buffer, 0, count);
            }
            return output.toByteArray();
        }
    }

    private static FirebaseConfig parse(ForecastApplication app, byte[] data) throws JSONException, ConfigTooLarge {
        if (data.length > MAX_BYTES) throw new ConfigTooLarge();
        try {
            return FirebaseConfig.selectAndroidApp(new JSONObject(new String(data, StandardCharsets.UTF_8)),
                    app.getPackageName());
        } catch (StackOverflowError ex) {
            throw new JSONException("Invalid Firebase client configuration");
        }
    }

    private static void save(ForecastApplication app, FirebaseConfig config) throws JSONException {
        app.setUpPush(config);
        showMessage(app, R.string.firebase_client_saved);
    }

    private static void showMessage(Context context, int label) {
        Toast.makeText(context, label, Toast.LENGTH_LONG).show();
    }

    private static final class ConfigTooLarge extends IOException { }

    private NotificationSetup() { }
}
