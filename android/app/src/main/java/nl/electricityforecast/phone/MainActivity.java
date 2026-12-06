package nl.electricityforecast.phone;

import android.Manifest;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Insets;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.provider.Settings;
import android.text.InputType;
import android.view.MenuItem;
import android.view.View;
import android.view.WindowInsets;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;

import com.google.android.material.appbar.MaterialToolbar;
import com.google.android.material.button.MaterialButtonToggleGroup;
import com.google.android.material.bottomsheet.BottomSheetDialog;
import com.google.android.material.dialog.MaterialAlertDialogBuilder;

import java.io.IOException;
import java.security.GeneralSecurityException;
import java.time.DateTimeException;
import java.time.Instant;
import java.time.LocalDate;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import org.json.JSONException;

public final class MainActivity extends AppCompatActivity {
    private static final String ASKED_FOR_NOTIFICATIONS = "askedForNotifications";
    private static final int REQUEST_NOTIFICATIONS = 1;
    private static final long CHART_CACHE_MS = 60_000;
    private static final int[] PRICE_LABELS = {R.string.today, R.string.tomorrow, R.string.next_seven_days};
    private static final int[] TREND_LABELS = {R.string.seven_days, R.string.thirty_days, R.string.ninety_days};
    private static final int[] TREND_DAYS = {7, 30, 90};

    private MenuItem refresh;
    private Button enableNotifications;
    private Button applyChargeTimer;
    private AlertDialog chargeTimerDialog;
    private PriceChartView chart;
    private ForecastOverview outlook;
    private AccuracyPanel accuracy;
    private MaterialButtonToggleGroup viewTabs;
    private MaterialButtonToggleGroup periodTabs;
    private final Button[] periods = new Button[3];
    private final ExecutorService chartLoader = Executors.newSingleThreadExecutor();
    private final Map<Integer, Cached<MarketSeries>> seriesCache = new HashMap<>();
    private final Map<Integer, Cached<AccuracySeries>> accuracyCache = new HashMap<>();
    private Future<?> chartRequest;
    private PhoneApi.Cancellation chartCancellation;
    private ConnectionSettings cachedSettings;
    private LocalDate cacheDate;
    private boolean started;
    private int selectedTab = R.id.tab_prices;
    private int pricePeriod;
    private int trendPeriod = 1;
    private int accuracyLead = 1;
    private LocalDate accuracyDate;
    private int chartGeneration;
    private final Runnable chargeTimerListener = this::render;
    private final Runnable chargeTimerExpiry = this::render;
    private final SharedPreferences.OnSharedPreferenceChangeListener listener =
            (preferences, key) -> render();

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        if (state != null) {
            selectedTab = state.getInt("selectedTab", R.id.tab_prices);
            pricePeriod = state.getInt("pricePeriod");
            trendPeriod = state.getInt("trendPeriod", 1);
            accuracyLead = state.getInt("accuracyLead", 1);
            String savedDate = state.getString("accuracyDate");
            if (savedDate != null) accuracyDate = LocalDate.parse(savedDate);
        }
        setContentView(R.layout.activity_main);
        if (Build.VERSION.SDK_INT >= 30) {
            findViewById(R.id.screen).setOnApplyWindowInsetsListener((view, insets) -> {
                Insets edges = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return insets;
            });
        }
        MaterialToolbar toolbar = findViewById(R.id.toolbar);
        toolbar.inflateMenu(R.menu.phone_actions);
        refresh = toolbar.getMenu().findItem(R.id.action_refresh);
        toolbar.setOnMenuItemClickListener(item -> {
            if (item.getItemId() == R.id.action_settings) {
                showSettings();
                return true;
            }
            if (item.getItemId() == R.id.action_refresh) {
                SyncJob.request(this, SyncJob.REFRESH);
                seriesCache.clear();
                accuracyCache.clear();
                loadChart(true);
                return true;
            }
            return false;
        });
        enableNotifications = findViewById(R.id.enable_notifications);
        enableNotifications.setOnClickListener(view -> enableNotifications());
        applyChargeTimer = findViewById(R.id.apply_charge_timer);
        applyChargeTimer.setOnClickListener(view -> confirmChargeTimer());
        chart = findViewById(R.id.price_chart);
        outlook = findViewById(R.id.weekly_outlook);
        outlook.setOnDaySelected(this::openForecastDay);
        accuracy = findViewById(R.id.accuracy_panel);
        accuracy.setOnChoice(this::selectAccuracyLead, this::selectAccuracyDate);
        viewTabs = findViewById(R.id.view_tabs);
        periodTabs = findViewById(R.id.period_tabs);
        chart.setOnSelectionChangedListener((sample, information) ->
                optionalText(R.id.series_detail, sample == null ? "" : information));
        findViewById(R.id.tab_prices).setOnClickListener(view -> switchTab(view.getId()));
        findViewById(R.id.tab_trends).setOnClickListener(view -> switchTab(view.getId()));
        findViewById(R.id.tab_accuracy).setOnClickListener(view -> switchTab(view.getId()));
        periods[0] = findViewById(R.id.period_primary);
        periods[1] = findViewById(R.id.period_secondary);
        periods[2] = findViewById(R.id.period_tertiary);
        for (int index = 0; index < periods.length; index++) {
            int choice = index;
            periods[index].setOnClickListener(view -> switchPeriod(choice));
        }
        renderTabs();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putInt("selectedTab", selectedTab);
        state.putInt("pricePeriod", pricePeriod);
        state.putInt("trendPeriod", trendPeriod);
        state.putInt("accuracyLead", accuracyLead);
        if (accuracyDate != null) state.putString("accuracyDate", accuracyDate.toString());
    }

    @Override protected void onStart() {
        super.onStart();
        started = true;
        Store.preferences(this).registerOnSharedPreferenceChangeListener(listener);
        ChargeTimerAction.listen(chargeTimerListener);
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
        ChargeTimerAction.unlisten(chargeTimerListener);
        applyChargeTimer.removeCallbacks(chargeTimerExpiry);
        if (chargeTimerDialog != null) chargeTimerDialog.dismiss();
        Store.preferences(this).unregisterOnSharedPreferenceChangeListener(listener);
        super.onStop();
    }

    @Override protected void onDestroy() {
        chartLoader.shutdownNow();
        super.onDestroy();
    }

    private void switchTab(int tab) {
        if (selectedTab == tab) return;
        selectedTab = tab;
        renderTabs();
        loadChart(false);
    }

    private void switchPeriod(int index) {
        boolean trends = selectedTab == R.id.tab_trends;
        if (index == (trends ? trendPeriod : pricePeriod)) return;
        if (trends) trendPeriod = index;
        else pricePeriod = index;
        renderTabs();
        loadChart(false);
    }

    private void renderTabs() {
        viewTabs.check(selectedTab);
        boolean showAccuracy = selectedTab == R.id.tab_accuracy;
        findViewById(R.id.market_panel).setVisibility(showAccuracy ? View.GONE : View.VISIBLE);
        accuracy.setVisibility(showAccuracy ? View.VISIBLE : View.GONE);
        if (showAccuracy) {
            outlook.show(null);
            return;
        }
        boolean trends = selectedTab == R.id.tab_trends;
        int[] labels = trends ? TREND_LABELS : PRICE_LABELS;
        int selected = trends ? trendPeriod : pricePeriod;
        for (int index = 0; index < periods.length; index++) {
            periods[index].setText(labels[index]);
        }
        periodTabs.check(periods[selected].getId());
    }

    private void loadChart(boolean refreshData) {
        cancelChart();
        if (!started) return;
        LocalDate today = LocalDate.now(MarketSeries.AMSTERDAM);
        ConnectionSettings connection = Store.settings(this);
        if (!today.equals(cacheDate) || !Objects.equals(connection, cachedSettings)) {
            seriesCache.clear();
            accuracyCache.clear();
            cachedSettings = connection;
            cacheDate = today;
        }

        if (selectedTab == R.id.tab_accuracy) {
            loadAccuracy(connection, refreshData);
            return;
        }
        boolean history = selectedTab == R.id.tab_trends;
        int key = history ? 3 + trendPeriod : pricePeriod;
        int days = history ? TREND_DAYS[trendPeriod] : pricePeriod == 2 ? 7 : 1;
        LocalDate start = history ? today.minusDays(days) : today.plusDays(pricePeriod == 0 ? 0 : 1);
        Cached<MarketSeries> cached = seriesCache.get(key);
        String heading = MarketSeries.heading(start, days);
        showSeries(cached == null ? null : cached.data, heading);
        optionalText(R.id.series_status, "");
        if (connection == null) {
            optionalText(R.id.series_status, "Connect to your Pi in Settings to see prices.");
            return;
        }
        if (!refreshData && cached != null && cached.fresh()) return;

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
                    seriesCache.put(key, new Cached<>(result));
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

    private void selectAccuracyLead(int lead) {
        if (accuracyLead == lead) return;
        accuracyLead = lead;
        accuracyDate = null;
        loadChart(false);
    }

    private void selectAccuracyDate(LocalDate date) {
        accuracyDate = date;
        Cached<AccuracySeries> cached = accuracyCache.get(accuracyLead);
        if (cached != null) accuracy.show(cached.data, accuracyDate, accuracyLead);
    }

    private void loadAccuracy(ConnectionSettings connection, boolean refreshData) {
        int lead = accuracyLead;
        Cached<AccuracySeries> cached = accuracyCache.get(lead);
        accuracy.show(cached == null ? null : cached.data, accuracyDate, lead);
        if (connection == null) {
            accuracy.status(getString(R.string.connect_pi_short));
            return;
        }
        if (!refreshData && cached != null && cached.fresh()) return;

        accuracy.status(getString(R.string.accuracy_loading));
        int generation = chartGeneration;
        PhoneApi.Cancellation cancellation = new PhoneApi.Cancellation();
        chartCancellation = cancellation;
        chartRequest = chartLoader.submit(() -> {
            try {
                PhoneApi api = new PhoneApi(connection);
                AccuracySeries result = new AccuracySeries(api.accuracy(AccuracySeries.LOOKBACK_DAYS, lead, cancellation));
                runOnUiThread(() -> {
                    if (!started || generation != chartGeneration) return;
                    accuracyCache.put(lead, new Cached<>(result));
                    accuracy.show(result, accuracyDate, lead);
                });
            } catch (IOException | JSONException | IllegalArgumentException | DateTimeException ex) {
                String message = chartError(ex);
                runOnUiThread(() -> {
                    if (started && generation == chartGeneration) accuracy.status(message);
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
        boolean prices = selectedTab == R.id.tab_prices;
        text(R.id.series_heading, series == null ? heading : series.heading);
        text(R.id.series_minimum, series == null ? "—" : series.minimum());
        text(R.id.series_average, series == null ? "—" : series.average());
        text(R.id.series_maximum, series == null ? "—" : series.maximum());
        optionalText(R.id.series_note, series == null ? "" : series.note());
        findViewById(R.id.chart_legend_published).setVisibility(series != null && prices && series.hasPublished
                ? View.VISIBLE : View.GONE);
        findViewById(R.id.chart_legend_estimated).setVisibility(series != null && prices && series.hasEstimated
                ? View.VISIBLE : View.GONE);
        outlook.show(prices && pricePeriod == 2 ? series : null);
        if (series == null) chart.setData(Collections.emptyList(), false, null, null);
        else chart.setData(series.samples, series.daily, series.windowStart(), series.windowEnd());
    }

    private void openForecastDay(MarketSeries.ForecastDay day) {
        MarketSeries detail = day.detail;
        BottomSheetDialog dialog = new BottomSheetDialog(this);
        dialog.setTitle(detail.heading);
        View sheet = getLayoutInflater().inflate(R.layout.forecast_day_detail, null);
        androidx.core.view.ViewCompat.setAccessibilityPaneTitle(sheet, detail.heading);
        ((TextView) sheet.findViewById(R.id.forecast_day_title)).setText(detail.heading);
        TextView window = sheet.findViewById(R.id.forecast_day_window);
        window.setVisibility(day.window == null ? View.GONE : View.VISIBLE);
        if (day.window != null) {
            window.setText(day.window.timeLabel());
        }
        sheet.findViewById(R.id.forecast_day_published).setVisibility(detail.hasPublished ? View.VISIBLE : View.GONE);
        sheet.findViewById(R.id.forecast_day_estimated).setVisibility(detail.hasEstimated ? View.VISIBLE : View.GONE);
        TextView selected = sheet.findViewById(R.id.forecast_day_selection);
        PriceChartView chart = sheet.findViewById(R.id.forecast_day_chart);
        chart.hideSelectionDate();
        chart.setOnSelectionChangedListener((sample, information) -> selected.setText(information));
        chart.setData(detail.samples, false, detail.windowStart(), detail.windowEnd());
        if (day.window != null) chart.selectQuarter(day.window.start);
        dialog.setContentView(sheet);
        dialog.show();
    }

    private static final class Cached<T> {
        final T data;
        final long receivedAt = SystemClock.elapsedRealtime();

        Cached(T data) {
            this.data = data;
        }

        boolean fresh() { return SystemClock.elapsedRealtime() - receivedAt < CHART_CACHE_MS; }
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
        if (settings == null) syncMessage = getString(R.string.connect_pi_short);
        optionalText(R.id.sync_status, syncMessage);
        text(R.id.soc, snapshot == null || snapshot.soc == null ? "—" : snapshot.socText());
        optionalText(R.id.observed, snapshot == null ? "" : snapshot.observedText(now, false));
        optionalText(R.id.battery_details, snapshot == null ? "" : snapshot.batteryDetail(now));

        String window = snapshot == null ? "" : snapshot.chargeHeadline(now);
        optionalText(R.id.charge_window, window.isEmpty() ? "—" : window);
        String plan = "";
        if (snapshot != null) {
            if (snapshot.recommendationExpired(now)) plan = getString(R.string.refresh_plan_short);
            else if (snapshot.plan != null && window.isEmpty()) plan = snapshot.plan;
            else if (!window.isEmpty()) plan = chargeFacts(snapshot);
        }
        optionalText(R.id.plan, plan);
        String bill = window.isEmpty() || snapshot.chargeCost == null || snapshot.chargeEnergy == null ? ""
                : getString(R.string.charge_bill, snapshot.chargeCost, snapshot.chargeEnergy);
        optionalText(R.id.charge_bill, bill);
        renderCommute(snapshot, now);
        renderChargeTimer(settings, snapshot, now);
        String pushState = settings == null || !pushConfigured ? ""
                : preferences.getString(Store.PUSH_MESSAGE, "Connecting push notifications…");
        optionalText(R.id.push_status, pushState);
    }

    private void renderCommute(Snapshot snapshot, Instant now) {
        TextView view = findViewById(R.id.commute_estimate);
        Snapshot.CommuteEstimate commute = snapshot == null ? null : snapshot.upcomingCommute(now);
        if (commute == null) {
            view.setVisibility(View.GONE);
            return;
        }

        String departure = Snapshot.formatTime(commute.departure);
        if (commute.runsShort()) {
            view.setText(getString(R.string.commute_shortfall, commute.consumption));
            view.setContentDescription(getString(R.string.commute_shortfall_description, departure, commute.consumption));
        } else {
            view.setText(getString(R.string.commute_estimate, commute.consumption, commute.arrival));
            view.setContentDescription(getString(R.string.commute_estimate_description,
                    departure, commute.consumption, commute.arrival));
        }
        view.setTextColor(getColor(commute.belowReserve() ? R.color.forecast_orange : R.color.forecast_muted));
        view.setVisibility(View.VISIBLE);
    }

    private void renderChargeTimer(ConnectionSettings settings, Snapshot snapshot, Instant now) {
        applyChargeTimer.removeCallbacks(chargeTimerExpiry);
        boolean available = settings != null && snapshot != null && snapshot.canApplyChargeTimer(now);
        applyChargeTimer.setVisibility(available ? View.VISIBLE : View.GONE);
        applyChargeTimer.setEnabled(available && !ChargeTimerAction.blocked(settings, snapshot));
        optionalText(R.id.charge_timer_status, ChargeTimerAction.message(this, settings, snapshot));
        if (started && available) {
            Instant deadline = snapshot.chargeStarts.isBefore(snapshot.planExpiresAt)
                    ? snapshot.chargeStarts : snapshot.planExpiresAt;
            if (snapshot.batteryExpiresAt != null && snapshot.batteryExpiresAt.isBefore(deadline)) {
                deadline = snapshot.batteryExpiresAt;
            }
            long seconds = Math.min(ChronoUnit.SECONDS.between(now, deadline), 86_400L);
            applyChargeTimer.postDelayed(chargeTimerExpiry, (seconds + 1) * 1_000L);
        }
    }

    private void confirmChargeTimer() {
        ConnectionSettings settings = Store.settings(this);
        Snapshot selected = Store.snapshot(this);
        if (settings == null || selected == null || !selected.canApplyChargeTimer(Instant.now())) {
            render();
            return;
        }
        if (chargeTimerDialog != null || ChargeTimerAction.blocked(settings, selected)) return;
        chargeTimerDialog = new MaterialAlertDialogBuilder(this)
                .setTitle(R.string.charge_timer_confirm_title)
                .setMessage(getString(R.string.charge_timer_confirm_text, Snapshot.formatTime(selected.chargeStarts),
                        Snapshot.formatTime(selected.chargeEnds)))
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.charge_timer_confirm, (dialog, button) -> applyChargeTimer(settings, selected))
                .create();
        chargeTimerDialog.setOnDismissListener(dialog -> chargeTimerDialog = null);
        chargeTimerDialog.show();
    }

    private void applyChargeTimer(ConnectionSettings settings, Snapshot selected) {
        Snapshot snapshot = Store.snapshot(this);
        if (!settings.equals(Store.settings(this)) || snapshot == null || !snapshot.canApplyChargeTimer(Instant.now())
                || !selected.chargeStarts.equals(snapshot.chargeStarts) || !selected.chargeEnds.equals(snapshot.chargeEnds)) {
            Toast.makeText(this, R.string.charge_timer_changed, Toast.LENGTH_SHORT).show();
            SyncJob.request(this, SyncJob.STATUS);
            render();
            return;
        }
        ChargeTimerAction.submit(this, settings, snapshot);
    }

    private String chargeFacts(Snapshot snapshot) {
        var facts = new ArrayList<String>(4);
        String duration = snapshot.chargeDurationText();
        if (!duration.isEmpty()) facts.add(duration);
        if (snapshot.targetSoc != null && snapshot.chargeStarts != null) {
            facts.add(getString(R.string.charge_target_short, Math.round(snapshot.targetSoc)));
        }
        boolean estimated = "estimate".equals(snapshot.chargePriceStatus);
        if (snapshot.chargePrice != null && snapshot.chargeCost == null) {
            facts.add(getString(estimated ? R.string.charge_estimated_price : R.string.charge_price,
                    snapshot.chargePrice));
        } else if (estimated) {
            facts.add(getString(R.string.chart_estimated));
        }
        if (snapshot.restoresReserve) facts.add(getString(R.string.charge_below_reserve));
        return String.join(" · ", facts);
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

        AlertDialog dialog = new MaterialAlertDialogBuilder(this).setTitle(R.string.settings).setView(scroll)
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
