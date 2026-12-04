package nl.electricityforecast.phone;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Insets;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.text.InputType;
import android.view.View;
import android.view.WindowInsets;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.IOException;
import java.security.GeneralSecurityException;
import java.time.Instant;

import org.json.JSONException;

public final class MainActivity extends Activity {
    private static final String ASKED_FOR_NOTIFICATIONS = "askedForNotifications";
    private static final int REQUEST_NOTIFICATIONS = 1;

    private Button refresh;
    private Button enableNotifications;
    private final SharedPreferences.OnSharedPreferenceChangeListener listener =
            (preferences, key) -> render();

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        setContentView(R.layout.activity_main);
        if (Build.VERSION.SDK_INT >= 30) {
            findViewById(R.id.screen).setOnApplyWindowInsetsListener((view, insets) -> {
                Insets edges = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return insets;
            });
        }
        refresh = findViewById(R.id.refresh);
        refresh.setOnClickListener(view -> SyncJob.request(this, SyncJob.REFRESH));
        findViewById(R.id.settings).setOnClickListener(view -> showSettings());
        enableNotifications = findViewById(R.id.enable_notifications);
        enableNotifications.setOnClickListener(view -> enableNotifications());
    }

    @Override protected void onStart() {
        super.onStart();
        Store.preferences(this).registerOnSharedPreferenceChangeListener(listener);
        SyncJob.request(this, SyncJob.STATUS);
        PushService.sync(this);
    }

    @Override protected void onResume() {
        super.onResume();
        render();
    }

    @Override protected void onStop() {
        Store.preferences(this).unregisterOnSharedPreferenceChangeListener(listener);
        super.onStop();
    }

    private void render() {
        ConnectionSettings settings = Store.settings(this);
        Snapshot snapshot = Store.snapshot(this);
        Instant now = Instant.now();
        SharedPreferences preferences = Store.preferences(this);
        boolean pushConfigured = ((ForecastApplication) getApplication()).pushConfigured();
        boolean notifications = getSystemService(NotificationManager.class).areNotificationsEnabled();
        refresh.setEnabled(settings != null);
        enableNotifications.setVisibility(pushConfigured && !notifications ? View.VISIBLE : View.GONE);

        String syncMessage = preferences.getString(Store.SYNC_MESSAGE, "");
        if (settings == null) {
            syncMessage = "Open Settings to connect to your Raspberry Pi.";
        } else if (snapshot != null) {
            String savedAt = "Last synced " + Snapshot.formatTime(snapshot.updatedAt);
            syncMessage = syncMessage.isEmpty() ? savedAt : syncMessage + "\n" + savedAt;
        } else if (syncMessage.isEmpty()) {
            syncMessage = "Waiting for the first update from the Pi.";
        }
        text(R.id.sync_status, syncMessage);
        text(R.id.soc, snapshot == null ? "—" : snapshot.socText());
        text(R.id.observed, snapshot == null ? "No battery reading yet."
                : snapshot.observedText(now, true));
        optionalText(R.id.battery_details, snapshot == null ? "" : snapshot.batteryDetail(now));

        String plan = snapshot == null || snapshot.plan == null ? "No charging plan yet." : snapshot.plan;
        if (snapshot != null && snapshot.recommendationExpired(now)) {
            plan = "The previous recommendation has expired. Tap Refresh for a new plan.";
        }
        optionalText(R.id.charge_window, snapshot == null ? "" : snapshot.chargeWindow(now));
        text(R.id.plan, plan);
        optionalText(R.id.forecast_issued, snapshot == null || snapshot.forecastAt == null ? ""
                : "Issued " + Snapshot.formatTime(snapshot.forecastAt));
        text(R.id.forecast, snapshot == null || snapshot.forecast == null
                ? "The forecast will appear after the Pi has saved a forecast." : snapshot.forecast);
        String pushState = settings == null ? "" : !pushConfigured ? "This build has no push configuration."
                : preferences.getString(Store.PUSH_MESSAGE, "Connecting push notifications…");
        optionalText(R.id.push_status, pushState);
    }

    private void text(int id, String value) {
        ((TextView) findViewById(id)).setText(value);
    }

    private void optionalText(int id, String value) {
        TextView view = findViewById(id);
        view.setText(value);
        view.setVisibility(value.isEmpty() ? View.GONE : View.VISIBLE);
    }

    private void showSettings() {
        ConnectionSettings active = Store.settings(this);
        ScrollView scroll = new ScrollView(this);
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        int inset = Math.round(24 * getResources().getDisplayMetrics().density);
        form.setPadding(inset, inset / 2, inset, inset / 2);
        form.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        scroll.addView(form);
        EditText url = addField(form, "Pi HTTPS address", active == null ? "" : active.origin.toString(),
                InputType.TYPE_TEXT_VARIATION_URI);
        url.setHint("https://prices.example.com");
        EditText token = addField(form, "App access token", active == null ? "" : active.token,
                InputType.TYPE_TEXT_VARIATION_PASSWORD);
        EditText accessId = addField(form, "Cloudflare service token ID (optional)",
                active == null ? "" : active.accessId, InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        EditText accessSecret = addField(form, "Cloudflare service token secret (optional)",
                active == null ? "" : active.accessSecret, InputType.TYPE_TEXT_VARIATION_PASSWORD);
        TextView error = new TextView(this);
        error.setTextColor(0xFF9E3024);
        error.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        form.addView(error);

        AlertDialog dialog = new AlertDialog.Builder(this).setTitle(R.string.settings).setView(scroll)
                .setNegativeButton(android.R.string.cancel, null).setPositiveButton("Save", null).create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(view -> {
            try {
                ConnectionSettings connection = new ConnectionSettings(url.getText().toString(),
                        token.getText().toString(), accessId.getText().toString(), accessSecret.getText().toString());
                Store.saveSettings(this, connection);
                dialog.dismiss();
                ChargeWidget.renderAll(this);
                SyncJob.request(this, SyncJob.STATUS);
                PushService.sync(this);
                render();
            } catch (IllegalArgumentException ex) {
                error.setText(ex.getMessage());
            } catch (GeneralSecurityException | IOException | JSONException ex) {
                error.setText(R.string.connection_save_error);
            }
        }));
        dialog.show();
    }

    private EditText addField(LinearLayout form, String label, String value, int input) {
        TextView title = new TextView(this);
        title.setText(label);
        EditText field = new EditText(this);
        field.setId(View.generateViewId());
        title.setLabelFor(field.getId());
        field.setInputType(InputType.TYPE_CLASS_TEXT | input);
        field.setSingleLine(true);
        field.setText(value);
        form.addView(title);
        form.addView(field);
        return field;
    }

    private void enableNotifications() {
        SharedPreferences preferences = Store.preferences(this);
        if (Build.VERSION.SDK_INT >= 33 && (!preferences.getBoolean(ASKED_FOR_NOTIFICATIONS, false)
                || shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))) {
            preferences.edit().putBoolean(ASKED_FOR_NOTIFICATIONS, true).apply();
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST_NOTIFICATIONS);
        } else {
            startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                    .putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName()));
        }
    }

    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code == REQUEST_NOTIFICATIONS) render();
    }
}
