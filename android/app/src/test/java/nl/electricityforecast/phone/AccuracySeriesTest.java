package nl.electricityforecast.phone;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import java.time.LocalDate;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

public class AccuracySeriesTest {
    @Test public void showsLatestAvailableDateAndRetainsOtherChoicesAcrossGaps() throws Exception {
        AccuracySeries series = new AccuracySeries(new JSONObject().put("days", new JSONArray()
                .put(day("2026-10-25"))
                .put(day("2026-10-28"))));
        assertEquals(LocalDate.parse("2026-10-28"), series.selectedDay(null).date);
        assertEquals(LocalDate.parse("2026-10-25"), series.selectedDay(LocalDate.parse("2026-10-25")).date);
        assertEquals(LocalDate.parse("2026-10-28"), series.selectedDay(LocalDate.parse("2026-10-27")).date);
        AccuracySeries empty = new AccuracySeries(new JSONObject().put("days", new JSONArray()));
        assertNull(empty.selectedDay(null));
    }

    @Test public void keepsActualAndOriginalForecastDistinctAtTheRepeatedHour() throws Exception {
        LocalDate date = LocalDate.parse("2026-10-25");
        long start = date.atStartOfDay(MarketSeries.AMSTERDAM).toEpochSecond();
        long summer = start + 8 * 900;
        long winter = summer + 3600;
        JSONObject row = day(date.toString()).put("quarters", new JSONArray()
                .put(quarter(summer, 0.21, 0.26, 0.20, 0.32))
                .put(quarter(winter, -0.02, 0.11, 0.04, 0.18)));
        AccuracySeries.Day day = new AccuracySeries.Day(row);
        assertEquals(0.09, day.mae, 1e-10);
        assertEquals(summer, day.actual.get(0).epochSeconds);
        assertEquals(winter, day.forecast.get(1).epochSeconds);
        assertEquals(-0.02, day.actual.get(1).price, 1e-10);
        assertEquals(0.11, day.forecast.get(1).price, 1e-10);
        assertEquals(0.20, day.forecast.get(0).low, 1e-10);
        assertEquals(0.18, day.forecast.get(1).high, 1e-10);
    }

    private static JSONObject day(String date) throws Exception {
        return new JSONObject().put("date", date).put("mae", 0.09).put("quarters", new JSONArray());
    }

    private static JSONObject quarter(long time, double actual, double median, double low, double high)
            throws Exception {
        return new JSONObject().put("ts", time).put("actual", actual).put("p50", median)
                .put("p10", low).put("p90", high);
    }
}
