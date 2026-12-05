package nl.electricityforecast.phone;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.os.Bundle;
import android.util.AttributeSet;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.TreeMap;

/** Price columns on a real-time axis, or on an Amsterdam calendar-day axis for history. */
public final class PriceChartView extends View {
    private static final ZoneId AMSTERDAM = ZoneId.of("Europe/Amsterdam");
    private static final DateTimeFormatter HOUR = DateTimeFormatter.ofPattern("HH:mm", Locale.ENGLISH);
    private static final DateTimeFormatter DAY = DateTimeFormatter.ofPattern("d MMM", Locale.ENGLISH);
    private static final DateTimeFormatter DETAIL_DAY = DateTimeFormatter.ofPattern("EEE d MMM", Locale.ENGLISH);
    private static final DateTimeFormatter DETAIL_TIME = DateTimeFormatter.ofPattern("HH:mm z", Locale.ENGLISH);
    private static final int PUBLISHED = 0xffff9254;
    private static final int ESTIMATED = 0xffbcada2;
    private static final int COMPARISON_BAND = 0x40bcada2;
    private static final int COMPARISON_BAR = 0xc0ff9254;
    private static final int TEXT = 0xffc5b7ab;
    private static final int GRID = 0xff39312d;
    private static final int BASELINE = 0xff8c776a;
    private static final int SELECTED = 0xfff7ede5;
    private static final String NO_DATA = "No prices for this period.";

    /** A quarter start, or any Amsterdam timestamp in the day represented by a daily mean. */
    public static final class Sample {
        public final long epochSeconds;
        public final double price;
        public final Double low;
        public final Double high;
        public final boolean published;

        public Sample(long epochSeconds, double price, Double low, Double high, boolean published) {
            this.epochSeconds = epochSeconds;
            this.price = price;
            this.low = low;
            this.high = high;
            this.published = published;
        }
    }

    public interface SelectionListener {
        void onSelectionChanged(Sample sample, String description);
    }

    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final RectF plot = new RectF();
    private final float density;
    private final float labelSize;
    private final int touchSlop;
    private final List<Tick> timeTicks = new ArrayList<>();
    private final List<Tick> priceTicks = new ArrayList<>();
    private List<Sample> samples = Collections.emptyList();
    private final Map<Long, Sample> comparison = new HashMap<>();
    private SelectionListener selectionListener;
    private LocalDate firstDay;
    private boolean daily;
    private boolean showSelectionDate = true;
    private double axisStart;
    private double axisEnd;
    private double floor;
    private double ceiling;
    private Long windowStart;
    private Long windowEnd;
    private int selected = -1;
    private float downX;
    private float downY;
    private boolean scrubbing;

    public PriceChartView(Context context) {
        this(context, null);
    }

    public PriceChartView(Context context, AttributeSet attrs) {
        super(context, attrs);
        density = getResources().getDisplayMetrics().density;
        labelSize = android.util.TypedValue.applyDimension(android.util.TypedValue.COMPLEX_UNIT_SP,
                11, getResources().getDisplayMetrics());
        touchSlop = ViewConfiguration.get(context).getScaledTouchSlop();
        paint.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
        setFocusable(true);
        setClickable(true);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES);
        publishSelection();
    }

    public void setOnSelectionChangedListener(SelectionListener listener) {
        selectionListener = listener;
        publishSelection();
    }

    void hideSelectionDate() {
        showSelectionDate = false;
        publishSelection();
    }

    void selectQuarter(long timestamp) {
        for (int i = 0; i < samples.size(); i++) {
            if (samples.get(i).epochSeconds == timestamp) {
                select(i);
                return;
            }
        }
    }

    public void setData(List<Sample> prices, boolean daily, Long windowStartEpochSeconds,
                        Long windowEndEpochSeconds) {
        comparison.clear();
        updateData(prices, daily, windowStartEpochSeconds, windowEndEpochSeconds);
    }

    void setComparisonData(List<Sample> actual, List<Sample> forecast) {
        comparison.clear();
        for (Sample sample : forecast) comparison.put(sample.epochSeconds, sample);
        updateData(actual, false, null, null);
    }

    private void updateData(List<Sample> prices, boolean daily, Long windowStartEpochSeconds,
                            Long windowEndEpochSeconds) {
        Sample previous = selected >= 0 && this.daily == daily ? samples.get(selected) : null;
        this.daily = daily;
        windowStart = windowStartEpochSeconds;
        windowEnd = windowEndEpochSeconds;
        TreeMap<Long, Sample> ordered = new TreeMap<>();
        for (Sample sample : prices) {
            // Guard against malformed timestamps outside Instant's supported calendar range.
            if (sample.epochSeconds >= -62135596800L && sample.epochSeconds < 253402300800L) {
                long slot = daily ? day(sample.epochSeconds).toEpochDay() : sample.epochSeconds;
                ordered.put(slot, sample);
            }
        }
        samples = new ArrayList<>(ordered.values());
        timeTicks.clear();
        priceTicks.clear();
        selected = -1;
        if (!samples.isEmpty()) {
            firstDay = day(samples.get(0).epochSeconds);
            LocalDate lastDay = day(samples.get(samples.size() - 1).epochSeconds);
            axisStart = daily ? firstDay.toEpochDay() : startOf(firstDay);
            axisEnd = daily ? lastDay.toEpochDay() + 1 : startOf(lastDay.plusDays(1));
            long now = Instant.now().getEpochSecond();
            for (int i = 0; i < samples.size(); i++) {
                Sample sample = samples.get(i);
                if (previous != null && previous.epochSeconds == sample.epochSeconds) {
                    selected = i;
                    break;
                }
                if (!daily && now >= sample.epochSeconds && now < sample.epochSeconds + 900
                        && Double.isFinite(sample.price)) {
                    selected = i;
                } else if (selected == -1 && Double.isFinite(sample.price)) {
                    selected = i;
                }
            }
            if (selected == -1) selected = 0;
            calculatePriceScale();
            calculateTimeTicks();
        }
        publishSelection();
        invalidate();
    }

    private void calculatePriceScale() {
        double low = 0;
        double high = 0;
        for (Sample sample : samples) {
            if (!Double.isFinite(sample.price)) continue;
            low = Math.min(low, sample.price);
            high = Math.max(high, sample.price);
            if (showRange(sample)) {
                low = Math.min(low, sample.low);
                high = Math.max(high, sample.high);
            }
        }
        for (Sample forecast : comparison.values()) {
            if (!Double.isFinite(forecast.price)) continue;
            low = Math.min(low, forecast.price);
            high = Math.max(high, forecast.price);
            if (showRange(forecast)) {
                low = Math.min(low, forecast.low);
                high = Math.max(high, forecast.high);
            }
        }
        if (high == low) high += 0.05;
        double span = high - low;
        double step = 0.01;
        if (Double.isFinite(span) && span > step * 4) {
            double magnitude = Math.pow(10, Math.floor(Math.log10(span / 4)));
            double rough = span / 4 / magnitude;
            step = magnitude * (rough <= 1 ? 1 : rough <= 2 ? 2 : rough <= 2.5 ? 2.5 : rough <= 5 ? 5 : 10);
        }
        floor = Math.floor(low / step) * step;
        ceiling = Math.ceil(high / step) * step;
        // Keep room for an uncertainty cap or a selected dot at the edge of the chart.
        int decimals = Math.abs(step * 100 - Math.rint(step * 100)) < 0.01 ? 2 : 3;
        String priceFormat = "%." + decimals + "f";
        for (int i = 0; i < 10 && floor + step * i <= ceiling + step / 100; i++) {
            double value = floor + step * i;
            if (Math.abs(value) < step / 100) value = 0;
            priceTicks.add(new Tick(value, String.format(Locale.ENGLISH, priceFormat, value)));
        }
        floor -= step * 0.17;
        ceiling += step * 0.17;
    }

    private void calculateTimeTicks() {
        timeTicks.clear();
        float width = plot.width();
        if (samples.isEmpty() || width <= 0) return;
        if (daily) {
            int days = (int) (axisEnd - axisStart);
            int count = Math.max(2, (int) (width / Math.max(labelSize * 4, dp(42))));
            int stride = Math.max(1, (int) Math.ceil(days / (double) count));
            for (int i = 0; i < days; i += stride) {
                timeTicks.add(new Tick(axisStart + i + 0.5, DAY.format(firstDay.plusDays(i))));
            }
        } else {
            int stride = width >= dp(235) ? 4 : 6;
            for (int hour = 0; hour < 24; hour += stride) {
                long timestamp = firstDay.atTime(hour, 0).atZone(AMSTERDAM).toEpochSecond();
                timeTicks.add(new Tick(timestamp, HOUR.format(firstDay.atTime(hour, 0))));
            }
        }
    }

    @Override protected void onSizeChanged(int width, int height, int oldWidth, int oldHeight) {
        super.onSizeChanged(width, height, oldWidth, oldHeight);
        float labelSpace = Math.max(dp(37), labelSize * 3.2f);
        plot.set(getPaddingLeft() + labelSpace, getPaddingTop() + labelSize + dp(11),
                width - getPaddingRight() - dp(7), height - getPaddingBottom() - labelSize - dp(12));
        calculateTimeTicks();
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        if (plot.width() <= 0 || plot.height() <= 0) return;
        if (samples.isEmpty()) {
            label(canvas, NO_DATA, plot.centerX(), plot.centerY(), Paint.Align.CENTER);
            return;
        }
        float zero = y(0);
        label(canvas, "€/kWh", plot.left, plot.top - dp(8), Paint.Align.LEFT);
        for (Tick tick : priceTicks) {
            float y = y(tick.position);
            line(canvas, plot.left, y, plot.right, y, tick.position == 0 ? BASELINE : GRID, dp(1));
            label(canvas, tick.label, plot.left - dp(7), y + labelSize * 0.31f, Paint.Align.RIGHT);
        }
        for (Tick tick : timeTicks) {
            float x = x(tick.position);
            label(canvas, tick.label, x, plot.bottom + labelSize + dp(6), Paint.Align.CENTER);
        }

        canvas.save();
        canvas.clipRect(plot);
        if (!daily && windowStart != null && windowEnd != null && windowStart < windowEnd) {
            float from = x(Math.max(axisStart, windowStart));
            float to = x(Math.min(axisEnd, windowEnd));
            if (from < to) {
                paint.setColor(0x28ff9254);
                canvas.drawRect(from, plot.top, to, plot.bottom, paint);
            }
        }
        if (!daily) {
            long now = Instant.now().getEpochSecond();
            if (now >= axisStart && now < axisEnd) {
                float current = x(now);
                line(canvas, current, plot.top, current, plot.bottom, BASELINE, dp(1));
            }
        }
        float slot = (float) (plot.width() * (daily ? 1 : 900) / (axisEnd - axisStart));
        float halfBar = Math.min(dp(17), slot * (daily ? 0.34f : 0.4f));
        if (!comparison.isEmpty()) drawComparisonBand(canvas, slot);
        for (int i = 0; i < samples.size(); i++) {
            Sample sample = samples.get(i);
            float at = x(coordinate(sample));
            if (!Double.isFinite(sample.price)) {
                if (daily) line(canvas, at - halfBar, zero, at + halfBar, zero, TEXT, dp(1));
                continue;
            }
            float end = y(sample.price);
            int color = !comparison.isEmpty() ? COMPARISON_BAR : sample.published ? PUBLISHED : ESTIMATED;
            paint.setColor(i == selected ? SELECTED : color);
            if (Math.abs(end - zero) < dp(1)) {
                canvas.drawRect(at - halfBar, zero - dp(0.5f), at + halfBar, zero + dp(0.5f), paint);
            } else {
                canvas.drawRect(at - halfBar, Math.min(end, zero), at + halfBar, Math.max(end, zero), paint);
            }
        }
        if (!comparison.isEmpty()) drawComparisonLine(canvas);
        if (selected >= 0) drawSelection(canvas, samples.get(selected));
        canvas.restore();
    }

    private void drawComparisonBand(Canvas canvas, float slot) {
        paint.setColor(COMPARISON_BAND);
        for (Sample actual : samples) {
            Sample forecast = comparison.get(actual.epochSeconds);
            if (forecast == null || !showRange(forecast)) continue;
            float center = x(coordinate(forecast));
            canvas.drawRect(center - slot * 0.5f, y(forecast.high),
                    center + slot * 0.5f, y(forecast.low), paint);
        }
    }

    private void drawComparisonLine(Canvas canvas) {
        Sample previous = null;
        for (Sample actual : samples) {
            Sample forecast = comparison.get(actual.epochSeconds);
            if (forecast == null || !Double.isFinite(forecast.price)) {
                previous = null;
                continue;
            }
            if (previous != null && previous.epochSeconds + 900 == forecast.epochSeconds) {
                line(canvas, x(coordinate(previous)), y(previous.price),
                        x(coordinate(forecast)), y(forecast.price), ESTIMATED, dp(1.7f));
            }
            previous = forecast;
        }
    }

    private void drawSelection(Canvas canvas, Sample sample) {
        float at = x(coordinate(sample));
        line(canvas, at, plot.top, at, plot.bottom, 0x70f7ede5, dp(1));
        Sample forecast = comparison.get(sample.epochSeconds);
        if (forecast != null && Double.isFinite(forecast.price)) {
            paint.setColor(ESTIMATED);
            canvas.drawCircle(at, y(forecast.price), dp(3), paint);
        }
        if (!Double.isFinite(sample.price)) return;
        if (showRange(sample)) {
            float from = y(sample.low);
            float to = y(sample.high);
            line(canvas, at, from, at, to, SELECTED, dp(1.3f));
            line(canvas, at - dp(4), from, at + dp(4), from, SELECTED, dp(1.3f));
            line(canvas, at - dp(4), to, at + dp(4), to, SELECTED, dp(1.3f));
        }
        paint.setColor(SELECTED);
        canvas.drawCircle(at, y(sample.price), dp(3), paint);
    }

    private void line(Canvas canvas, float x1, float y1, float x2, float y2, int color, float width) {
        paint.setColor(color);
        paint.setStrokeWidth(width);
        canvas.drawLine(x1, y1, x2, y2, paint);
    }

    private void label(Canvas canvas, String text, float x, float y, Paint.Align align) {
        paint.setColor(TEXT);
        paint.setTextSize(labelSize);
        paint.setTextAlign(align);
        canvas.drawText(text, x, y, paint);
    }

    @Override public boolean onTouchEvent(MotionEvent event) {
        if (samples.isEmpty()) return super.onTouchEvent(event);
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
                downX = event.getX();
                downY = event.getY();
                scrubbing = false;
                return true;
            case MotionEvent.ACTION_MOVE:
                float horizontal = Math.abs(event.getX() - downX);
                if (!scrubbing && horizontal > touchSlop && horizontal > Math.abs(event.getY() - downY)) {
                    scrubbing = true;
                    if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(true);
                }
                if (scrubbing) selectNearest(event.getX());
                return true;
            case MotionEvent.ACTION_UP:
                selectNearest(event.getX());
                performClick();
                if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(false);
                return true;
            case MotionEvent.ACTION_CANCEL:
                if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(false);
                return true;
            default:
                return super.onTouchEvent(event);
        }
    }

    private void selectNearest(float x) {
        int nearest = 0;
        float distance = Float.POSITIVE_INFINITY;
        for (int i = 0; i < samples.size(); i++) {
            float candidate = Math.abs(x(coordinate(samples.get(i))) - x);
            if (candidate < distance) {
                distance = candidate;
                nearest = i;
            }
        }
        select(nearest);
    }

    @Override public boolean performClick() {
        super.performClick();
        if (selected >= 0) sendAccessibilityEvent(AccessibilityEvent.TYPE_VIEW_SELECTED);
        return true;
    }

    @Override public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_DPAD_LEFT && step(-1)) return true;
        if (keyCode == KeyEvent.KEYCODE_DPAD_RIGHT && step(1)) return true;
        return super.onKeyDown(keyCode, event);
    }

    @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
        super.onInitializeAccessibilityNodeInfo(info);
        info.setScrollable(samples.size() > 1);
        if (selected > 0) info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_BACKWARD);
        if (selected >= 0 && selected + 1 < samples.size()) {
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_FORWARD);
        }
    }

    @Override public boolean performAccessibilityAction(int action, Bundle arguments) {
        if (action == AccessibilityNodeInfo.ACTION_SCROLL_FORWARD && step(1)) return true;
        if (action == AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD && step(-1)) return true;
        return super.performAccessibilityAction(action, arguments);
    }

    private boolean step(int amount) {
        int next = selected + amount;
        if (next < 0 || next >= samples.size()) return false;
        select(next);
        sendAccessibilityEvent(AccessibilityEvent.TYPE_VIEW_SELECTED);
        return true;
    }

    private void select(int index) {
        if (selected == index) return;
        selected = index;
        publishSelection();
        invalidate();
    }

    private void publishSelection() {
        Sample sample = selected < 0 ? null : samples.get(selected);
        String description = sample == null ? NO_DATA : describe(sample);
        setContentDescription((daily ? "Daily electricity price chart. " : "Quarter-hour electricity price chart. ")
                + description);
        if (selectionListener != null) selectionListener.onSelectionChanged(sample, description);
    }

    private String describe(Sample sample) {
        long start = sample.epochSeconds;
        String date = showSelectionDate ? DETAIL_DAY.format(day(start)) : "";
        if (!daily) {
            ZonedDateTime from = Instant.ofEpochSecond(start).atZone(AMSTERDAM);
            ZonedDateTime to = from.plusMinutes(15);
            String fromLabel = from.getOffset().equals(to.getOffset()) ? HOUR.format(from) : DETAIL_TIME.format(from);
            String range = fromLabel + "–" + DETAIL_TIME.format(to);
            date = date.isEmpty() ? range : date + " · " + range;
        }
        if (!Double.isFinite(sample.price)) return date + "\nNo price data.";
        Sample forecast = comparison.get(start);
        if (forecast != null && Double.isFinite(forecast.price)) {
            String text = date + "\n" + priceText(sample.price) + " · Actual"
                    + "\n" + priceText(forecast.price) + " · Original estimate";
            if (showRange(forecast)) text += "\n" + priceRangeText(forecast.low, forecast.high) + " · Estimated range";
            return text;
        }
        if (!daily && showRange(sample)) {
            return date + "\n" + priceRangeText(sample.low, sample.high) + " · Estimated range"
                    + "\n" + priceText(sample.price) + " · Typical";
        }
        String text = date + "\n" + priceText(sample.price) + (daily ? " average" : "")
                + (sample.published ? " · Published" : " · Estimated");
        if (showRange(sample)) {
            text += "\n" + priceRangeText(sample.low, sample.high) + " · Low to high";
        }
        return text;
    }

    private static String priceText(double value) {
        return money(value) + "/kWh";
    }

    private static String priceRangeText(double low, double high) {
        return money(low) + "–" + money(high) + "/kWh";
    }

    private static String money(double value) {
        return String.format(Locale.ENGLISH, "%s€%.3f", value < 0 ? "−" : "", Math.abs(value));
    }

    private boolean showRange(Sample sample) {
        return (daily || !sample.published) && sample.low != null && sample.high != null && Double.isFinite(sample.low)
                && Double.isFinite(sample.high) && sample.low <= sample.high;
    }

    private static LocalDate day(long seconds) {
        return Instant.ofEpochSecond(seconds).atZone(AMSTERDAM).toLocalDate();
    }

    private static long startOf(LocalDate date) {
        return date.atStartOfDay(AMSTERDAM).toEpochSecond();
    }

    private double coordinate(Sample sample) {
        return daily ? day(sample.epochSeconds).toEpochDay() + 0.5 : sample.epochSeconds + 450;
    }

    private float x(double coordinate) {
        return plot.left + (float) ((coordinate - axisStart) / (axisEnd - axisStart)) * plot.width();
    }

    private float y(double price) {
        return plot.bottom - (float) ((price - floor) / (ceiling - floor)) * plot.height();
    }

    private float dp(float value) {
        return value * density;
    }

    private static final class Tick {
        final double position;
        final String label;

        Tick(double position, String label) {
            this.position = position;
            this.label = label;
        }
    }
}
