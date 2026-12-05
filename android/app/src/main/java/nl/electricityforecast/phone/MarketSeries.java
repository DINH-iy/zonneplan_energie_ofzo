package nl.electricityforecast.phone;

import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.ZonedDateTime;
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
    private static final DateTimeFormatter TIME_WITH_ZONE = DateTimeFormatter.ofPattern("HH:mm z", Locale.ENGLISH);

    final List<Sample> samples = new ArrayList<>();
    final List<ForecastDay> forecastDays = new ArrayList<>();
    final String heading;
    final boolean daily;
    boolean hasPublished;
    boolean hasEstimated;
    private final Values values = new Values();
    private String note;
    private ChargeWindow window;
    private int chargeQuarters;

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
        result.chargeQuarters = Math.max(0, json.optInt("charge_quarters", 0));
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

        for (int day = 0; day < days; day++) {
            LocalDate date = start.plusDays(day);
            long dayStart = date.atStartOfDay(AMSTERDAM).toEpochSecond();
            long dayEnd = date.plusDays(1).atStartOfDay(AMSTERDAM).toEpochSecond();
            MarketSeries detail = result.daily ? new MarketSeries(heading(date, 1), false) : result;
            detail.chargeQuarters = result.chargeQuarters;
            for (long ts = dayStart; ts < dayEnd; ts += QUARTER_SECONDS) {
                Sample sample = quarters.get(ts);
                if (sample != null) {
                    detail.values.add(sample.price, sample.price, sample.price, 1);
                    detail.hasPublished |= sample.published;
                    detail.hasEstimated |= !sample.published;
                }
                detail.samples.add(sample == null ? missing(ts) : sample);
            }
            detail.window = cheapestWindow(detail.samples, result.chargeQuarters);
            detail.setPriceNote(detail.values.count, detail.samples.size());
            if (!result.daily) return detail;

            result.forecastDays.add(new ForecastDay(date, detail));
            result.hasPublished |= detail.hasPublished;
            result.hasEstimated |= detail.hasEstimated;
            // Weekly bars summarize full days. The tapped day still shows every available quarter.
            Values prices = detail.values;
            if (prices.count == detail.samples.size()) {
                result.samples.add(new Sample(dayStart, prices.mean(), prices.min, prices.max, !detail.hasEstimated));
                result.values.add(prices.mean(), prices.min, prices.max, prices.count);
            } else {
                result.samples.add(missing(dayStart));
            }
        }

        result.setPriceNote(quarters.size(), (int) ((until - from) / QUARTER_SECONDS));
        return result;
    }

    private void setPriceNote(int available, int expected) {
        if (available == 0) {
            note = "No prices yet.";
            return;
        }
        note = available < expected ? available + "/" + expected + " quarters" : "";
        if (window != null) {
            String lowPriceWindow = window.timeLabel() + " · €" + amount(window.mean) + "/kWh";
            note = note.isEmpty() ? lowPriceWindow : note + "\n" + lowPriceWindow;
        }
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
        result.note = observedDays + "/" + days + " days"
                + (fullDays == observedDays ? "" : " · " + fullDays + " complete")
                + (scoredDays == 0 ? "" : "\nNext-day error · €" + amount(error / scoredDays) + "/kWh");
        return result;
    }

    private static ChargeWindow cheapestWindow(List<Sample> quarters, int length) {
        if (length <= 0 || length > quarters.size()) return null;
        double best = Double.POSITIVE_INFINITY;
        double total = 0;
        int available = 0;
        int bestStart = -1;
        for (int index = 0; index < quarters.size(); index++) {
            double price = quarters.get(index).price;
            if (Double.isFinite(price)) {
                total += price;
                available++;
            }
            if (index >= length) {
                double removed = quarters.get(index - length).price;
                if (Double.isFinite(removed)) {
                    total -= removed;
                    available--;
                }
            }
            if (available == length && total < best - 1e-10) {
                best = total;
                bestStart = index - length + 1;
            }
        }
        if (bestStart < 0) return null;

        boolean published = true;
        boolean completeRange = true;
        double low = 0;
        double high = 0;
        for (int index = bestStart; index < bestStart + length; index++) {
            Sample sample = quarters.get(index);
            if (sample.published) {
                low += sample.price;
                high += sample.price;
            } else {
                published = false;
                if (sample.low == null || sample.high == null || sample.low > sample.high) {
                    completeRange = false;
                } else {
                    low += sample.low;
                    high += sample.high;
                }
            }
        }
        long start = quarters.get(bestStart).epochSeconds;
        return new ChargeWindow(start, start + length * QUARTER_SECONDS, best / length, published,
                completeRange ? low / length : null, completeRange ? high / length : null);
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
    Long windowStart() { return window == null ? null : window.start; }
    Long windowEnd() { return window == null ? null : window.end; }
    int chargeMinutes() { return chargeQuarters * 15; }

    static final class ForecastDay {
        final LocalDate date;
        final ChargeWindow window;
        final MarketSeries detail;

        ForecastDay(LocalDate date, MarketSeries detail) {
            this.date = date;
            this.detail = detail;
            this.window = detail.window;
        }
    }

    static final class ChargeWindow {
        final long start;
        final long end;
        final double mean;
        final boolean published;
        final Double low;
        final Double high;

        ChargeWindow(long start, long end, double mean, boolean published, Double low, Double high) {
            this.start = start;
            this.end = end;
            this.mean = mean;
            this.published = published;
            this.low = low;
            this.high = high;
        }

        String timeLabel() {
            ZonedDateTime from = Instant.ofEpochSecond(start).atZone(AMSTERDAM);
            ZonedDateTime to = Instant.ofEpochSecond(end).atZone(AMSTERDAM);
            if (!from.getOffset().equals(to.getOffset())
                    || AMSTERDAM.getRules().getValidOffsets(from.toLocalDateTime()).size() > 1
                    || AMSTERDAM.getRules().getValidOffsets(to.toLocalDateTime()).size() > 1) {
                return TIME_WITH_ZONE.format(from) + "–" + TIME_WITH_ZONE.format(to);
            }
            String endTime = to.toLocalDate().equals(from.toLocalDate()) ? TIME.format(to) : "24:00";
            return TIME.format(from) + "–" + endTime;
        }
    }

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
