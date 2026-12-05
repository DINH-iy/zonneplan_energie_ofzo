package nl.electricityforecast.phone;

import android.content.Context;
import android.util.AttributeSet;
import android.view.LayoutInflater;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import com.google.android.material.dialog.MaterialAlertDialogBuilder;

import java.time.LocalDate;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.function.Consumer;
import java.util.function.IntConsumer;

public final class AccuracyPanel extends LinearLayout {
    private static final DateTimeFormatter DATE = DateTimeFormatter.ofPattern("EEE d MMM", Locale.ENGLISH);
    private final Button leadButton;
    private final Button dayButton;
    private final TextView error;
    private final TextView status;
    private final TextView selection;
    private final PriceChartView chart;
    private AccuracySeries data;
    private AccuracySeries.Day day;
    private int lead;

    public AccuracyPanel(Context context, AttributeSet attrs) {
        super(context, attrs);
        setOrientation(VERTICAL);
        LayoutInflater.from(context).inflate(R.layout.accuracy_panel, this, true);
        leadButton = findViewById(R.id.accuracy_lead);
        dayButton = findViewById(R.id.accuracy_day);
        error = findViewById(R.id.accuracy_error);
        status = findViewById(R.id.accuracy_status);
        selection = findViewById(R.id.accuracy_selection);
        chart = findViewById(R.id.accuracy_chart);
        chart.hideSelectionDate();
        chart.setOnSelectionChangedListener((sample, description) -> selection.setText(description));
    }

    void setOnChoice(IntConsumer onLead, Consumer<LocalDate> onDay) {
        leadButton.setOnClickListener(view -> chooseLead(onLead));
        dayButton.setOnClickListener(view -> chooseDay(onDay));
    }

    void show(AccuracySeries data, LocalDate preferred, int lead) {
        this.data = data;
        this.lead = lead;
        day = data == null ? null : data.selectedDay(preferred);
        leadButton.setText(leadLabel(lead));
        dayButton.setText(day == null ? getContext().getString(R.string.accuracy_date) : DATE.format(day.date));
        dayButton.setEnabled(day != null);
        findViewById(R.id.accuracy_comparison).setVisibility(day == null ? GONE : VISIBLE);
        if (day == null) {
            chart.setComparisonData(Collections.emptyList(), Collections.emptyList());
        } else {
            String mae = String.format(Locale.ENGLISH, "%.3f", day.mae);
            error.setText(getContext().getString(R.string.accuracy_error, mae));
            chart.setComparisonData(day.actual, day.forecast);
        }
        status(data != null && day == null ? getContext().getString(R.string.accuracy_empty) : "");
    }

    void status(String message) {
        status.setVisibility(message.isEmpty() ? GONE : VISIBLE);
        status.setText(message);
    }

    private String leadLabel(int days) {
        return getResources().getQuantityString(R.plurals.accuracy_lead, days, days);
    }

    private void chooseLead(IntConsumer chosen) {
        String[] options = new String[7];
        for (int i = 0; i < options.length; i++) options[i] = leadLabel(i + 1);
        new MaterialAlertDialogBuilder(getContext()).setTitle(R.string.accuracy_forecast_lead)
                .setSingleChoiceItems(options, lead - 1, (dialog, index) -> {
                    dialog.dismiss();
                    chosen.accept(index + 1);
                }).show();
    }

    private void chooseDay(Consumer<LocalDate> chosen) {
        if (data == null || day == null) return;
        List<AccuracySeries.Day> recent = new ArrayList<>(data.days);
        Collections.reverse(recent);
        String[] options = new String[recent.size()];
        for (int i = 0; i < recent.size(); i++) options[i] = DATE.format(recent.get(i).date);
        new MaterialAlertDialogBuilder(getContext()).setTitle(R.string.accuracy_date)
                .setSingleChoiceItems(options, recent.indexOf(day), (dialog, index) -> {
                    dialog.dismiss();
                    chosen.accept(recent.get(index).date);
                }).show();
    }
}
