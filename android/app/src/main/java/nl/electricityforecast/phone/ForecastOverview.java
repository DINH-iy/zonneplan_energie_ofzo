package nl.electricityforecast.phone;

import android.content.Context;
import android.util.AttributeSet;
import android.view.LayoutInflater;
import android.view.View;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.core.view.ViewCompat;
import androidx.core.view.accessibility.AccessibilityNodeInfoCompat.AccessibilityActionCompat;

import java.time.format.DateTimeFormatter;
import java.util.Locale;
import java.util.function.Consumer;

/** A compact list of the Pi's next seven days, using its configured charging-window length. */
public final class ForecastOverview extends LinearLayout {
    private static final DateTimeFormatter DATE = DateTimeFormatter.ofPattern("EEE d MMM", Locale.ENGLISH);
    private static final DateTimeFormatter SPOKEN_DATE = DateTimeFormatter.ofPattern("EEEE d MMMM", Locale.ENGLISH);
    private final TextView subtitle;
    private final LinearLayout rows;
    private Consumer<MarketSeries.ForecastDay> daySelected;

    public ForecastOverview(Context context) {
        this(context, null);
    }

    public ForecastOverview(Context context, AttributeSet attrs) {
        super(context, attrs);
        setOrientation(VERTICAL);
        LayoutInflater.from(context).inflate(R.layout.forecast_overview, this, true);
        ViewCompat.setAccessibilityHeading(findViewById(R.id.forecast_window_title), true);
        subtitle = findViewById(R.id.forecast_window_subtitle);
        rows = findViewById(R.id.forecast_window_rows);
        setVisibility(GONE);
    }

    void setOnDaySelected(Consumer<MarketSeries.ForecastDay> listener) {
        daySelected = listener;
    }

    void show(MarketSeries series) {
        rows.removeAllViews();
        if (series == null || series.forecastDays.isEmpty()) {
            setVisibility(GONE);
            return;
        }
        Context context = getContext();
        int minutes = series.chargeMinutes();
        if (minutes > 0) {
            String duration = minutes % 60 == 0 ? context.getString(R.string.forecast_window_hours, minutes / 60)
                    : minutes < 60 ? context.getString(R.string.forecast_window_minutes, minutes)
                    : context.getString(R.string.forecast_window_hours_minutes, minutes / 60, minutes % 60);
            subtitle.setText(context.getString(R.string.forecast_window_subtitle, duration));
        } else {
            subtitle.setText(R.string.forecast_window_units);
        }
        LayoutInflater inflater = LayoutInflater.from(context);
        for (MarketSeries.ForecastDay day : series.forecastDays) {
            View row = inflater.inflate(R.layout.forecast_window_row, rows, false);
            ViewCompat.setScreenReaderFocusable(row, true);
            bind(row, day);
            row.setOnClickListener(clicked -> {
                if (daySelected != null) daySelected.accept(day);
            });
            ViewCompat.replaceAccessibilityAction(row, AccessibilityActionCompat.ACTION_CLICK,
                    context.getString(R.string.forecast_view_day), (clicked, arguments) -> clicked.performClick());
            rows.addView(row);
        }
        setVisibility(VISIBLE);
    }

    private void bind(View row, MarketSeries.ForecastDay day) {
        Context context = getContext();
        TextView date = row.findViewById(R.id.forecast_window_date);
        TextView clock = row.findViewById(R.id.forecast_window_clock);
        TextView price = row.findViewById(R.id.forecast_window_price);
        TextView band = row.findViewById(R.id.forecast_window_band);
        ImageView source = row.findViewById(R.id.forecast_window_source);
        date.setText(DATE.format(day.date));
        String spokenDate = SPOKEN_DATE.format(day.date);
        MarketSeries.ChargeWindow window = day.window;
        if (window == null) {
            price.setText(R.string.forecast_window_missing);
            row.setContentDescription(context.getString(R.string.forecast_window_missing_description, spokenDate));
            return;
        }

        String timeLabel = window.timeLabel();
        clock.setText(wrappableRange(timeLabel));
        clock.setVisibility(VISIBLE);
        source.setVisibility(VISIBLE);
        source.setImageResource(window.published ? R.drawable.forecast_window_published
                : R.drawable.forecast_window_estimated);
        boolean hasRange = !window.published && window.low != null && window.high != null;
        String value = money(window.mean);
        price.setText(value);
        if (hasRange) {
            String range = context.getString(R.string.forecast_window_price_range, money(window.low), money(window.high));
            band.setText(wrappableRange(range));
            band.setVisibility(VISIBLE);
            row.setContentDescription(context.getString(R.string.forecast_window_range_description,
                    spokenDate, timeLabel, value, range));
        } else {
            int description = window.published ? R.string.forecast_window_published_description
                    : R.string.forecast_window_estimated_description;
            row.setContentDescription(context.getString(description, spokenDate, timeLabel, value));
        }
    }

    private static String money(double price) {
        return String.format(Locale.ENGLISH, "%s€%.3f", price <= -0.0005 ? "−" : "", Math.abs(price));
    }

    private static String wrappableRange(String range) {
        // Wrap after the separator while preserving the original text for speech.
        return range.replace("–", "–\u200b");
    }
}
