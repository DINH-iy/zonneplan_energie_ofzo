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
import android.os.SystemClock;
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
import java.time.DateTimeException;
import java.time.Instant;
import java.time.LocalDate;
import java.util.Collections;
import java.util.HashMap;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import org.json.JSONException;

public final class MainActivity extends Activity {
    private static final String ASKED_FOR_NOTIFICATIONS = "askedForNotifications";
    private static final int REQUEST_NOTIFICATIONS = 1;
    private static final long CHART_CACHE_MS = 60_000;
    private static final int[] PRICE_LABELS = {R.string.today, R.string.tomorrow, R.string.next_seven_days};
    private static final int[] TREND_LABELS = {R.string.seven_days, R.string.thirty_days, R.string.ninety_days};
    private static final int[] TREND_DAYS = {7, 30, 90};

    private Button refresh;
    private Button enableNotifications;
    private PriceChartView chart;
    private final Button[] periods = new Button[3];
    private final ExecutorService chartLoader = Executors.newSingleThreadExecutor();
    private final Map<Integer, CachedSeries> seriesCache = new HashMap<>();
    private Future<?> chartRequest;
    private PhoneApi.Cancellation chartCancellation;
    private ConnectionSettings cachedSettings;
    private LocalDate cacheDate;
    private boolean started;
    private boolean trends;
    private boolean forecastExpanded;
    private int pricePeriod;
    private int trendPeriod = 1;
    private int chartGeneration;
    private final SharedPreferences.OnSharedPreferenceChangeListener listener =
            (preferences, key) -> render();

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        if (state != null) {
            trends = state.getBoolean("trends");
            pricePeriod = state.getInt("pricePeriod");
            trendPeriod = state.getInt("trendPeriod", 1);
            forecastExpanded = state.getBoolean("forecastExpanded");
        }
        setContentView(R.layout.activity_main);
        if (Build.VERSION.SDK_INT >= 30) {
            findViewById(R.id.screen).setOnApplyWindowInsetsListener((view, insets) -> {
                Insets edges = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return insets;
            });
        }
        refresh = findViewById(R.id.refresh);
        refresh.setOnClickListener(view -> {
            SyncJob.request(this, SyncJob.REFRESH);
            seriesCache.clear();
            loadChart(true);
        });
        findViewById(R.id.settings).setOnClickListener(view -> showSettings());
        enableNotifications = findViewById(R.id.enable_notifications);
        enableNotifications.setOnClickListener(view -> enableNotifications());
        chart = findViewById(R.id.price_chart);
        chart.setOnSelectionChangedListener((sample, information) ->
                optionalText(R.id.series_detail, sample == null ? "" : information));
        findViewById(R.id.tab_prices).setOnClickListener(view -> switchTab(false));
        findViewById(R.id.tab_trends).setOnClickListener(view -> switchTab(true));
        periods[0] = findViewById(R.id.period_primary);
        periods[1] = findViewById(R.id.period_secondary);
        periods[2] = findViewById(R.id.period_tertiary);
        for (int index = 0; index < periods.length; index++) {
            int choice = index;
            periods[index].setOnClickListener(view -> switchPeriod(choice));
        }
        findViewById(R.id.forecast_toggle).setOnClickListener(view -> {
            forecastExpanded = !forecastExpanded;
            renderForecastVisibility();
        });
        renderTabs();
        renderForecastVisibility();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putBoolean("trends", trends);
        state.putInt("pricePeriod", pricePeriod);
        state.putInt("trendPeriod", trendPeriod);
        state.putBoolean("forecastExpanded", forecastExpanded);
    }

    @Override protected void onStart() {
        super.onStart();
        started = true;
        Store.preferences(this).registerOnSharedPreferenceChangeListener(listener);
        SyncJob.request(this, SyncJob.STATUS);
        PushService.sync(this);
        loadChart(false);
    }

    @Override protected void onResume() {
        super.onResume();
        render();
    }

    @Override protected void onStop() {
        started = false;
        cancelChart();
        Store.preferences(this).unregisterOnSharedPreferenceChangeListener(listener);
        super.onStop();
    }

    @Override protected void onDestroy() {
        chartLoader.shutdownNow();
        super.onDestroy();
    }

    private void switchTab(boolean showTrends) {
        if (trends == showTrends) return;
        trends = showTrends;
        renderTabs();
        loadChart(false);
    }

    private void switchPeriod(int index) {
        if (index == (trends ? trendPeriod : pricePeriod)) return;
        if (trends) trendPeriod = index;
        else pricePeriod = index;
        renderTabs();
        loadChart(false);
    }

    private void renderTabs() {
        findViewById(R.id.tab_prices).setSelected(!trends);
        findViewById(R.id.tab_trends).setSelected(trends);
        int[] labels = trends ? TREND_LABELS : PRICE_LABELS;
        int selected = trends ? trendPeriod : pricePeriod;
        for (int index = 0; index < periods.length; index++) {
            periods[index].setText(labels[index]);
            periods[index].setSelected(index == selected);
        }
    }

    private void renderForecastVisibility() {
        findViewById(R.id.forecast_section).setVisibility(forecastExpanded ? View.VISIBLE : View.GONE);
        ((Button) findViewById(R.id.forecast_toggle)).setText(forecastExpanded
                ? R.string.hide_forecast_details : R.string.show_forecast_details);
    }

    private void loadChart(boolean refreshData) {
        cancelChart();
        if (!started) return;
        LocalDate today = LocalDate.now(MarketSeries.AMSTERDAM);
        ConnectionSettings connection = Store.settings(this);
        if (!today.equals(cacheDate) || !Objects.equals(connection, cachedSettings)) {
            seriesCache.clear();
            cachedSettings = connection;
            cacheDate = today;
        }

        boolean history = trends;
        int key = history ? 3 + trendPeriod : pricePeriod;
        int days = history ? TREND_DAYS[trendPeriod] : pricePeriod == 2 ? 7 : 1;
        LocalDate start = history ? today.minusDays(days) : today.plusDays(pricePeriod == 0 ? 0 : 1);
        CachedSeries cached = seriesCache.get(key);
        String heading = MarketSeries.heading(start, days);
        showSeries(cached == null ? null : cached.series, heading);
        optionalText(R.id.series_status, "");
        if (connection == null) {
            optionalText(R.id.series_status, "Connect to your Pi in Settings to see prices.");
            return;
        }
        if (!refreshData && cached != null && SystemClock.elapsedRealtime() - cached.receivedAt < CHART_CACHE_MS) {
            return;
        }

        optionalText(R.id.series_status, history ? "Loading price history…" : "Loading prices…");
        int generation = chartGeneration;
        PhoneApi.Cancellation cancellation = new PhoneApi.Cancellation();
        chartCancellation = cancellation;
        chartRequest = chartLoader.submit(() -> {
            try {
                PhoneApi api = new PhoneApi(connection);
                MarketSeries result = history
                        ? MarketSeries.history(api.history(days, cancellation), today, days)
                        : MarketSeries.prices(api.prices(start, days, cancellation), start, days);
                runOnUiThread(() -> {
                    if (!started || generation != chartGeneration) return;
                    seriesCache.put(key, new CachedSeries(result));
                    showSeries(result, heading);
                    optionalText(R.id.series_status, "");
                });
            } catch (IOException | JSONException | IllegalArgumentException | DateTimeException ex) {
                String message = chartError(ex);
                runOnUiThread(() -> {
                    if (started && generation == chartGeneration) optionalText(R.id.series_status, message);
                });
            }
        });
    }

    private void cancelChart() {
        chartGeneration++;
        if (chartRequest != null) chartRequest.cancel(true);
        if (chartCancellation != null) chartCancellation.cancel();
        chartRequest = null;
        chartCancellation = null;
    }

    private String chartError(Exception error) {
        if (error instanceof PhoneApi.HttpError) {
            int status = ((PhoneApi.HttpError) error).status;
            if (status == 404) return "The Pi needs the latest update to show chart data.";
            if (status == 401 || status == 403 || (status >= 300 && status < 400)) {
                return "The Pi rejected the connection. Check the connection details in Settings.";
            }
        }
        return "Could not load prices. Tap Refresh to try again.";
    }

    private void showSeries(MarketSeries series, String heading) {
        text(R.id.series_heading, series == null ? heading : series.heading);
        text(R.id.series_minimum, series == null ? "—" : series.minimum());
        text(R.id.series_average, series == null ? "—" : series.average());
        text(R.id.series_maximum, series == null ? "—" : series.maximum());
        optionalText(R.id.series_note, series == null ? "" : series.note());
        findViewById(R.id.legend_published).setVisibility(series != null && !trends && series.hasPublished
                ? View.VISIBLE : View.GONE);
        findViewById(R.id.legend_estimated).setVisibility(series != null && !trends && series.hasEstimated
                ? View.VISIBLE : View.GONE);
        if (series == null) chart.setData(Collections.emptyList(), false, null, null);
        else chart.setData(series.samples, series.daily, series.windowStart(), series.windowEnd());
    }

    private static final class CachedSeries {
        final MarketSeries series;
        final long receivedAt = SystemClock.elapsedRealtime();

        CachedSeries(MarketSeries series) {
            this.series = series;
        }
    }

    private void render() {
        ConnectionSettings settings = Store.settings(this);
        Snapshot snapshot = Store.snapshot(this);
        Instant now = Instant.now();
        SharedPreferences preferences = Store.preferences(this);
        boolean pushConfigured = ((ForecastApplication) getApplication()).pushConfigured();
        boolean notifications = getSystemService(NotificationManager.class).areNotificationsEnabled();
        refresh.setEnabled(settings != null);
        enableNotifications.setText(pushConfigured ? R.string.enable_notifications : R.string.setup_notifications);
        enableNotifications.setVisibility(settings != null && (!pushConfigured || !notifications)
                ? View.VISIBLE : View.GONE);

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
        text(R.id.soc, snapshot == null || snapshot.soc == null ? "—" : snapshot.socText());
        text(R.id.observed, snapshot == null ? "No battery reading yet."
                : snapshot.observedText(now, true));
        optionalText(R.id.battery_details, snapshot == null ? "" : snapshot.batteryDetail(now));

        String plan = snapshot == null || snapshot.plan == null ? "No charging plan yet." : snapshot.plan;
        if (snapshot != null && snapshot.recommendationExpired(now)) {
            plan = "The previous recommendation has expired. Tap Refresh for a new plan.";
        }
        optionalText(R.id.charge_window, snapshot == null ? "" : snapshot.chargeWindow(now));
        text(R.id.plan, plan.replace("**", ""));
        optionalText(R.id.forecast_issued, snapshot == null || snapshot.forecastAt == null ? ""
                : "Issued " + Snapshot.formatTime(snapshot.forecastAt));
        text(R.id.forecast, snapshot == null || snapshot.forecast == null
                ? "The forecast will appear after the Pi has saved a forecast." : snapshot.forecast.replace("**", ""));
        String pushState = settings == null || !pushConfigured ? ""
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
        error.setTextColor(0xFFFFB4A8);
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
                loadChart(false);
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
        if (!((ForecastApplication) getApplication()).pushConfigured()) {
            NotificationSetup.pick(this);
            return;
        }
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

    @Override protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (NotificationSetup.handleResult(this, requestCode, resultCode, data)) render();
    }

    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code == REQUEST_NOTIFICATIONS) render();
    }
}
