package nl.electricityforecast.phone;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.time.Instant;

import org.json.JSONObject;
import org.junit.Test;

public class CommuteSnapshotTest {
    private static final Instant NOW = Instant.parse("2026-12-06T17:00:00Z");
    private static final Instant DEPARTURE = Instant.parse("2026-12-07T07:00:00Z");

    @Test public void showsFutureCommuteAndChecksTheArrivalReserve() throws Exception {
        Snapshot.CommuteEstimate commute = new Snapshot(offer(8.7)).upcomingCommute(NOW);
        assertNotNull(commute);
        assertEquals(DEPARTURE, commute.departure);
        assertEquals(31.3, commute.consumption, 0);
        assertEquals(8.7, commute.arrival, 0);
        assertFalse(commute.belowReserve());

        Snapshot.CommuteEstimate low = new Snapshot(offer(4.5)).upcomingCommute(NOW);
        assertNotNull(low);
        assertTrue(low.belowReserve());
        assertFalse(low.runsShort());

        Snapshot.CommuteEstimate shortfall = new Snapshot(offer(-1.5)).upcomingCommute(NOW);
        assertNotNull(shortfall);
        assertTrue(shortfall.runsShort());
    }

    @Test public void hidesMissingExpiredOrInvalidCommuteData() throws Exception {
        JSONObject missing = offer(8.7);
        missing.remove("commute");
        assertNull(new Snapshot(missing).upcomingCommute(NOW));

        JSONObject incomplete = offer(8.7);
        incomplete.getJSONObject("commute").remove("consumption_soc");
        assertNull(new Snapshot(incomplete).upcomingCommute(NOW));

        JSONObject stale = offer(8.7);
        stale.getJSONObject("battery").put("stale", true);
        assertNull(new Snapshot(stale).upcomingCommute(NOW));

        JSONObject departed = offer(8.7);
        departed.getJSONObject("commute").put("departure_at", NOW.toString());
        assertNull(new Snapshot(departed).upcomingCommute(NOW));
    }

    private static JSONObject offer(double arrival) throws Exception {
        return new JSONObject().put("updated_at", NOW.toString())
                .put("battery", new JSONObject().put("stale", false).put("expires_at", NOW.plusSeconds(1800).toString()))
                .put("forecast", new JSONObject())
                .put("plan", new JSONObject())
                .put("commute", new JSONObject().put("departure_at", DEPARTURE.toString())
                        .put("consumption_soc", 31.3).put("arrival_soc_without_charge", arrival)
                        .put("arrival_reserve_soc", 5));
    }
}
