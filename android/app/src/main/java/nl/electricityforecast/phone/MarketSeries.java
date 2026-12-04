package nl.electricityforecast.phone;

import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import nl.electricityforecast.phone.PriceChartView.Sample;

final class MarketSeries {
    static final ZoneId AMSTERDAM = ZoneId.of("Europe/Amsterdam");
    private static final long QUARTER_SECONDS = 900;
    private static final DateTimeFormatter DATE = DateTimeFormatter.ofPattern("EEE d MMM", Locale.ENGLISH);
    private static final DateTimeFormatter TIME = DateTimeFormatter.ofPattern("HH:mm", Locale.ENGLISH)
            .withZone(AMSTERDAM);

    final List<Sample> samples = new ArrayList<>();
    final String heading;
    final boolean daily;
    boolean hasPublished;
    boolean hasEstimated;
    private final Values values = new Values();
    private String note;
    private Long windowStart;
    private Long windowEnd;

    private MarketSeries(String heading, boolean daily) {
        this.heading = heading;
        this.daily = daily;
    }

    static String heading(LocalDate start, int days) {
        if (days == 1) return DATE.format(start);
        return DATE.format(start) + " to " + DATE.format(start.plusDays(days - 1));
    }

    static MarketSeries prices(JSONObject json, LocalDate start, int days) throws JSONException {
        MarketSeries result = new MarketSeries(heading(start, days), days > 1);
        Map<Long, Sample> quarters = new HashMap<>();
        JSONArray rows = json.getJSONArray("quarters");
        long from = start.atStartOfDay(AMSTERDAM).toEpochSecond();
        long until = start.plusDays(days).atStartOfDay(AMSTERDAM).toEpochSecond();
        for (int i = 0; i < rows.length(); i++) {
            JSONObject row = rows.getJSONObject(i);
            long ts = row.getLong("ts");
            Double middle = number(row, "p50");
            if (ts < from || ts >= until || (ts - from) % QUARTER_SECONDS != 0 || middle == null) continue;
            boolean published = "published".equals(row.getString("source"));
            quarters.put(ts, new Sample(ts, middle, published ? null : number(row, "p10"),
                    published ? null : number(row, "p90"), published));
        }

        int publishedQuarters = 0;
        for (int day = 0; day < days; day++) {
            LocalDate date = start.plusDays(day);
            long dayStart = date.atStartOfDay(AMSTERDAM).toEpochSecond();
            long dayEnd = date.plusDays(1).atStartOfDay(AMSTERDAM).toEpochSecond();
            Values prices = new Values();
            boolean published = true;
            for (long ts = dayStart; ts < dayEnd; ts += QUARTER_SECONDS) {
                Sample sample = quarters.get(ts);
                if (sample != null) {
                    prices.add(sample.price, sample.price, sample.price, 1);
                    if (sample.published) publishedQuarters++;
                    else published = false;
                }
                if (!result.daily) {
                    result.samples.add(sample == null ? missing(ts) : sample);
                }
            }
            if (result.daily) {
                // Show complete-day summaries only, while retaining available quarters in the count.
                long ts = date.atStartOfDay(AMSTERDAM).toEpochSecond();
                if (prices.count == (dayEnd - dayStart) / QUARTER_SECONDS) {
                    result.samples.add(new Sample(ts, prices.mean(), prices.min, prices.max, published));
                    result.values.add(prices.mean(), prices.min, prices.max, prices.count);
                } else {
                    result.samples.add(missing(ts));
                }
            } else if (prices.count > 0) {
                result.values.add(prices.mean(), prices.min, prices.max, prices.count);
            }
        }

        int expected = (int) ((until - from) / QUARTER_SECONDS);
        int available = quarters.size();
        result.hasPublished = publishedQuarters > 0;
        result.hasEstimated = available > publishedQuarters;
        if (available == 0) {
            result.note = "No prices available for these dates yet.";
        } else {
            result.note = available + " of " + expected + " quarters";
            if (result.daily) result.note += "\nChart shows averages and price ranges for full days.";
            else result.findWindow(json.optInt("charge_quarters", 0));
        }
        return result;
    }

    static MarketSeries history(JSONObject json, LocalDate endExclusive, int days) throws JSONException {
        LocalDate start = endExclusive.minusDays(days);
        MarketSeries result = new MarketSeries(heading(start, days), true);
        Map<LocalDate, JSONObject> byDay = new HashMap<>();
        JSONArray rows = json.getJSONArray("days");
        for (int i = 0; i < rows.length(); i++) {
            JSONObject row = rows.getJSONObject(i);
            byDay.put(LocalDate.parse(row.getString("date")), row);
        }
        int observedDays = 0;
        int fullDays = 0;
        int scoredDays = 0;
        double error = 0;
        for (int day = 0; day < days; day++) {
            LocalDate date = start.plusDays(day);
            long ts = date.atStartOfDay(AMSTERDAM).toEpochSecond();
            JSONObject row = byDay.get(date);
            Double mean = row == null ? null : number(row, "mean");
            if (mean == null || row.optInt("observed") <= 0) {
                result.samples.add(missing(ts));
                continue;
            }
            Double min = number(row, "min");
            Double max = number(row, "max");
            result.samples.add(new Sample(ts, mean, min, max, true));
            result.values.add(mean, min == null ? mean : min, max == null ? mean : max, row.getInt("observed"));
            observedDays++;
            if (row.optInt("observed") == row.optInt("expected")) fullDays++;
            Double mae = number(row, "mae");
            if (mae != null) {
                scoredDays++;
                error += mae;
            }
        }
        result.note = observedDays + " of " + days + " days with prices"
                + (fullDays == observedDays ? "" : " · " + fullDays + " complete")
                + "\nNext-day forecast error: " + (scoredDays == 0 ? "waiting for scored days"
                : "€" + amount(error / scoredDays) + "/kWh average over " + scoredDays
                        + (scoredDays == 1 ? " day" : " days"));
        return result;
    }

    private void findWindow(int length) {
        if (length <= 0 || length > samples.size()) return;
        double best = Double.POSITIVE_INFINITY;
        double total = 0;
        int available = 0;
        for (int index = 0; index < samples.size(); index++) {
            double price = samples.get(index).price;
            if (Double.isFinite(price)) {
                total += price;
                available++;
            }
            if (index >= length) {
                double removed = samples.get(index - length).price;
                if (Double.isFinite(removed)) {
                    total -= removed;
                    available--;
                }
            }
            if (available == length && total < best) {
                best = total;
                windowStart = samples.get(index - length + 1).epochSeconds;
                windowEnd = samples.get(index).epochSeconds + QUARTER_SECONDS;
            }
        }
        if (windowStart != null) {
            Instant start = Instant.ofEpochSecond(windowStart);
            Instant end = Instant.ofEpochSecond(windowEnd);
            String endTime = end.atZone(AMSTERDAM).toLocalDate()
                    .equals(start.atZone(AMSTERDAM).toLocalDate()) ? TIME.format(end) : "24:00";
            note += "\nLowest-price window " + TIME.format(start) + "–" + endTime
                    + " · €" + amount(best / length) + "/kWh";
        }
    }

    private static Sample missing(long ts) {
        return new Sample(ts, Double.NaN, null, null, false);
    }

    private static Double number(JSONObject object, String key) {
        double value = object.optDouble(key, Double.NaN);
        return Double.isFinite(value) ? value : null;
    }

    private static String amount(double value) {
        return String.format(Locale.ENGLISH, "%.3f", value);
    }

    String minimum() { return values.count == 0 ? "—" : amount(values.min); }
    String average() { return values.count == 0 ? "—" : amount(values.mean()); }
    String maximum() { return values.count == 0 ? "—" : amount(values.max); }
    String note() { return note; }
    Long windowStart() { return windowStart; }
    Long windowEnd() { return windowEnd; }

    private static final class Values {
        double min = Double.POSITIVE_INFINITY;
        double max = Double.NEGATIVE_INFINITY;
        double sum;
        int count;

        void add(double mean, double lower, double upper, int observations) {
            min = Math.min(min, lower);
            max = Math.max(max, upper);
            sum += mean * observations;
            count += observations;
        }

        double mean() { return sum / count; }
    }
}
