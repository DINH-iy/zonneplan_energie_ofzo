package nl.electricityforecast.phone;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.time.LocalDate;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

public class MarketSeriesTest {
    @Test public void showsNegativePublishedWindowAtEndOfDay() throws Exception {
        LocalDate day = LocalDate.of(2026, 12, 7);
        JSONArray prices = new JSONArray();
        long start = day.atStartOfDay(MarketSeries.AMSTERDAM).toEpochSecond();
        for (int quarter = 0; quarter < 96; quarter++) {
            double price = quarter < 84 ? 0.28 : -0.02;
            prices.put(price(start + quarter * 900, price, price, price, "published"));
        }
        MarketSeries forecast = weekly(day, prices, 12);
        MarketSeries.ChargeWindow window = forecast.forecastDays.get(0).window;
        assertEquals(7, forecast.forecastDays.size());
        assertEquals(180, forecast.chargeMinutes());
        assertEquals("21:00–24:00", window.timeLabel());
        assertEquals(-0.02, window.mean, 1e-10);
        assertTrue(window.published);
        assertNull(forecast.forecastDays.get(1).window);
    }

    @Test public void keepsElapsedLengthAndBothOffsetsAtAutumnClockChange() throws Exception {
        LocalDate day = LocalDate.of(2026, 10, 25);
        JSONArray prices = new JSONArray();
        long start = day.atStartOfDay(MarketSeries.AMSTERDAM).toEpochSecond() + 6 * 900;
        prices.put(price(start, 0.10, 0.10, 0.10, "published"));
        for (int quarter = 1; quarter < 12; quarter++) {
            prices.put(price(start + quarter * 900, 0.15, 0.20, 0.25, "estimated"));
        }
        MarketSeries.ChargeWindow window = weekly(day, prices, 12).forecastDays.get(0).window;
        assertFalse(window.published);
        assertEquals(180 * 60, window.end - window.start);
        assertEquals("01:30 CEST–03:30 CET", window.timeLabel());
        assertEquals((0.10 + 11 * 0.15) / 12, window.low, 1e-10);
        assertEquals((0.10 + 11 * 0.25) / 12, window.high, 1e-10);
    }

    @Test public void leavesGapsAndDoesNotJoinWindowsAcrossCalendarDays() throws Exception {
        LocalDate day = LocalDate.of(2026, 12, 7);
        JSONArray prices = new JSONArray();
        long start = day.atStartOfDay(MarketSeries.AMSTERDAM).toEpochSecond();
        for (int quarter = 90; quarter < 102; quarter++) {
            prices.put(price(start + quarter * 900, 0.19, 0.22, 0.30, "estimated"));
        }
        for (int quarter = 12; quarter < 24; quarter++) {
            if (quarter != 16) prices.put(price(start + quarter * 900, 0.1, 0.2, 0.3, "estimated"));
        }
        MarketSeries forecast = weekly(day, prices, 12);
        assertNull(forecast.forecastDays.get(0).window);
        assertNull(forecast.forecastDays.get(1).window);
        assertTrue(Double.isNaN(forecast.samples.get(0).price));
    }

    private static MarketSeries weekly(LocalDate start, JSONArray prices, int chargeQuarters) throws Exception {
        return MarketSeries.prices(new JSONObject().put("quarters", prices)
                .put("charge_quarters", chargeQuarters), start, 7);
    }

    private static JSONObject price(long epoch, double low, double mean, double high, String source) throws Exception {
        return new JSONObject().put("ts", epoch).put("p10", low).put("p50", mean)
                .put("p90", high).put("source", source);
    }
}
