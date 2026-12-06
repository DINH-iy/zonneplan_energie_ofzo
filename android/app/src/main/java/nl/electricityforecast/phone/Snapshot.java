package nl.electricityforecast.phone;

import java.time.Duration;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.util.Locale;

import org.json.JSONException;
import org.json.JSONObject;

final class Snapshot {
    private static final ZoneId AMSTERDAM = ZoneId.of("Europe/Amsterdam");
    private static final DateTimeFormatter LOCAL_TIME = DateTimeFormatter
            .ofPattern("EEE d MMM, HH:mm z", Locale.ENGLISH)
            .withZone(AMSTERDAM);
    private static final DateTimeFormatter CHARGE_TIME = DateTimeFormatter
            .ofPattern("EEE HH:mm", Locale.ENGLISH).withZone(AMSTERDAM);
    private static final DateTimeFormatter CLOCK = DateTimeFormatter
            .ofPattern("HH:mm", Locale.ENGLISH).withZone(AMSTERDAM);

    final JSONObject json;
    final Instant updatedAt;
    final Instant observedAt;
    final Instant batteryExpiresAt;
    final Instant forecastAt;
    final Instant planExpiresAt;
    final Double soc;
    final String charging;
    final double rangeKm;
    final int minutesToFull;
    final boolean stale;
    final boolean refreshing;
    final boolean chargeTimerAvailable;
    final String window;
    final Instant chargeStarts;
    final Instant chargeEnds;
    final int chargeMinutes;
    final String chargePriceStatus;
    final Double chargePrice;
    final Double chargeCost;
    final Double chargeEnergy;
    final boolean restoresReserve;
    final Double targetSoc;
    final String plan;
    final String forecast;
    private final CommuteEstimate commute;

    Snapshot(JSONObject json) throws JSONException {
        this.json = json;
        JSONObject battery = json.getJSONObject("battery");
        JSONObject planJson = json.getJSONObject("plan");
        JSONObject forecastJson = json.getJSONObject("forecast");
        updatedAt = instant(json, "updated_at");
        if (updatedAt == null) throw new JSONException("Missing snapshot time");
        observedAt = instant(battery, "observed_at");
        batteryExpiresAt = instant(battery, "expires_at");
        forecastAt = instant(forecastJson, "issued_at");
        planExpiresAt = instant(planJson, "valid_until");
        double value = battery.optDouble("soc", Double.NaN);
        soc = Double.isFinite(value) && value >= 0 && value <= 100 ? value : null;
        charging = nullableText(battery, "charging");
        rangeKm = battery.optDouble("range_km", Double.NaN);
        minutesToFull = battery.optInt("minutes_to_full", -1);
        stale = battery.optBoolean("stale", true);
        refreshing = json.optBoolean("refreshing");
        chargeTimerAvailable = Boolean.TRUE.equals(json.opt("charge_timer_available"));
        window = nullableText(planJson, "window");
        chargeStarts = instant(planJson, "start_at");
        chargeEnds = instant(planJson, "end_at");
        chargeMinutes = planJson.optInt("duration_minutes", 0);
        chargePriceStatus = nullableText(planJson, "price_status");
        chargePrice = finiteNumber(planJson, "average_price");
        chargeCost = finiteNumber(planJson, "session_cost");
        chargeEnergy = finiteNumber(planJson, "grid_kwh");
        restoresReserve = "restore_reserve".equals(nullableText(planJson, "first_reason"));
        double target = planJson.optDouble("target_soc", Double.NaN);
        targetSoc = Double.isFinite(target) && target >= 0 && target <= 100 ? target : null;
        plan = nullableText(planJson, "summary");
        forecast = nullableText(forecastJson, "summary");
        commute = CommuteEstimate.parse(json.optJSONObject("commute"));
    }

    String socText() {
        return soc == null ? "Battery level unavailable" : String.format(Locale.ENGLISH, "%.0f%%", soc);
    }

    String observedText(Instant now, boolean full) {
        if (observedAt == null) return "Battery reading unavailable";
        long minutes = Math.max(0, Duration.between(observedAt, now).toMinutes());
        String age = minutes < 1 ? "just now" : minutes < 60 ? minutes + " min ago"
                : minutes < 1440 ? minutes / 60 + " h ago" : minutes / 1440 + " d ago";
        return (batteryIsStale(now) ? "Stale reading" : "Read") + " " + age
                + (full ? " · " + formatTime(observedAt) : "");
    }

    boolean batteryIsStale(Instant now) {
        return stale || (batteryExpiresAt != null && !now.isBefore(batteryExpiresAt));
    }

    boolean recommendationExpired(Instant now) {
        return window != null && (batteryIsStale(now) || (planExpiresAt != null && !now.isBefore(planExpiresAt)));
    }

    boolean canApplyChargeTimer(Instant now) {
        return chargeTimerAvailable && !refreshing && !batteryIsStale(now)
                && chargeStarts != null && now.isBefore(chargeStarts)
                && chargeEnds != null && chargeStarts.isBefore(chargeEnds)
                && planExpiresAt != null && now.isBefore(planExpiresAt);
    }

    CommuteEstimate upcomingCommute(Instant now) {
        return commute == null || batteryIsStale(now) || !now.isBefore(commute.departure) ? null : commute;
    }

    static final class CommuteEstimate {
        final Instant departure;
        final double consumption;
        final double arrival;
        final Double reserve;

        private CommuteEstimate(Instant departure, double consumption, double arrival, Double reserve) {
            this.departure = departure;
            this.consumption = consumption;
            this.arrival = arrival;
            this.reserve = reserve;
        }

        private static CommuteEstimate parse(JSONObject json) {
            if (json == null) return null;
            Instant departure = instant(json, "departure_at");
            Double consumption = finiteNumber(json, "consumption_soc");
            Double arrival = finiteNumber(json, "arrival_soc_without_charge");
            Double reserve = finiteNumber(json, "arrival_reserve_soc");
            if (departure == null || consumption == null || consumption < 0 || arrival == null || arrival > 100) {
                return null;
            }
            if (reserve != null && (reserve < 0 || reserve > 100)) reserve = null;
            return new CommuteEstimate(departure, consumption, arrival, reserve);
        }

        boolean runsShort() {
            return arrival < 0;
        }

        boolean belowReserve() {
            return runsShort() || (reserve != null && arrival < reserve);
        }
    }

    String chargeWindow(Instant now) {
        if (window == null || recommendationExpired(now)) return "";
        return targetSoc == null ? window : window + String.format(Locale.ENGLISH, " · target %.0f%%", targetSoc);
    }

    String chargeHeadline(Instant now) {
        if (recommendationExpired(now)) return "";
        if (chargeStarts == null || chargeEnds == null) return chargeWindow(now);
        var start = chargeStarts.atZone(AMSTERDAM);
        var end = chargeEnds.atZone(AMSTERDAM);
        if (!start.getOffset().equals(end.getOffset())) {
            return formatTime(chargeStarts) + " – " + formatTime(chargeEnds);
        }
        String endLabel = start.toLocalDate().equals(end.toLocalDate())
                ? CLOCK.format(chargeEnds) : CHARGE_TIME.format(chargeEnds);
        return CHARGE_TIME.format(chargeStarts) + "–" + endLabel;
    }

    String chargeDurationText() {
        if (chargeMinutes <= 0) return "";
        int hours = chargeMinutes / 60;
        int minutes = chargeMinutes % 60;
        return hours == 0 ? minutes + " min" : minutes == 0
                ? hours + " h" : hours + " h " + minutes + " min";
    }

    String batteryDetail(Instant now) {
        StringBuilder text = new StringBuilder();
        boolean oldReading = batteryIsStale(now);
        if (!oldReading && charging != null && !charging.trim().isEmpty()) text.append(charging);
        if (!oldReading && minutesToFull > 0) {
            if (text.length() > 0) text.append(" · ");
            text.append(minutesToFull).append(" min to full");
        }
        if (!oldReading && Double.isFinite(rangeKm) && rangeKm >= 0) {
            if (text.length() > 0) text.append(" · ");
            text.append(Math.round(rangeKm)).append(" km range");
        }
        return text.toString();
    }

    static String formatTime(Instant instant) {
        return LOCAL_TIME.format(instant);
    }

    private static Double finiteNumber(JSONObject json, String key) {
        double value = json.optDouble(key, Double.NaN);
        return Double.isFinite(value) ? value : null;
    }

    private static String nullableText(JSONObject json, String key) {
        return json.isNull(key) ? null : json.optString(key, null);
    }

    private static Instant instant(JSONObject json, String key) {
        String value = nullableText(json, key);
        if (value == null) return null;
        try {
            return OffsetDateTime.parse(value).toInstant();
        } catch (DateTimeParseException ex) {
            return null;
        }
    }
}
