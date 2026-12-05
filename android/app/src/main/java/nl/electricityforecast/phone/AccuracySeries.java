package nl.electricityforecast.phone;

import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import nl.electricityforecast.phone.PriceChartView.Sample;

final class AccuracySeries {
    static final int LOOKBACK_DAYS = 14;
    final List<Day> days = new ArrayList<>();

    AccuracySeries(JSONObject response) throws JSONException {
        JSONArray rows = response.getJSONArray("days");
        for (int i = 0; i < rows.length(); i++) {
            days.add(new Day(rows.getJSONObject(i)));
        }
    }

    Day selectedDay(LocalDate preferred) {
        for (Day day : days) {
            if (day.date.equals(preferred)) return day;
        }
        return days.isEmpty() ? null : days.get(days.size() - 1);
    }

    static final class Day {
        final LocalDate date;
        final double mae;
        final List<Sample> actual = new ArrayList<>();
        final List<Sample> forecast = new ArrayList<>();

        Day(JSONObject row) throws JSONException {
            date = LocalDate.parse(row.getString("date"));
            mae = row.getDouble("mae");
            JSONArray quarters = row.getJSONArray("quarters");
            for (int i = 0; i < quarters.length(); i++) {
                JSONObject quarter = quarters.getJSONObject(i);
                long timestamp = quarter.getLong("ts");
                actual.add(new Sample(timestamp, quarter.getDouble("actual"), null, null, true));
                forecast.add(new Sample(timestamp, quarter.getDouble("p50"), quarter.getDouble("p10"),
                        quarter.getDouble("p90"), false));
            }
        }
    }
}
