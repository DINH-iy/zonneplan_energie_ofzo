package nl.electricityforecast.phone;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.time.Instant;

import org.json.JSONObject;
import org.junit.Test;

public class ChargeTimerSnapshotTest {
    private static final Instant NOW = Instant.parse("2026-12-05T19:00:00Z");

    @Test public void requiresExplicitCapabilityAndAFutureWindow() throws Exception {
        JSONObject data = offer();
        assertTrue(new Snapshot(data).canApplyChargeTimer(NOW));
        data.put("charge_timer_available", "true");
        assertFalse(new Snapshot(data).canApplyChargeTimer(NOW));
        data.remove("charge_timer_available");
        assertFalse(new Snapshot(data).canApplyChargeTimer(NOW));
        JSONObject started = offer();
        started.getJSONObject("plan").put("start_at", NOW.toString());
        assertFalse(new Snapshot(started).canApplyChargeTimer(NOW));
    }

    @Test public void refusesExpiredAndIncompleteWindows() throws Exception {
        JSONObject expired = offer();
        expired.getJSONObject("plan").put("valid_until", NOW.toString());
        assertFalse(new Snapshot(expired).canApplyChargeTimer(NOW));
        JSONObject invalid = offer();
        invalid.getJSONObject("plan").put("end_at", "2026-12-06T01:00:00Z");
        assertFalse(new Snapshot(invalid).canApplyChargeTimer(NOW));
        JSONObject incomplete = offer();
        incomplete.getJSONObject("plan").remove("end_at");
        assertFalse(new Snapshot(incomplete).canApplyChargeTimer(NOW));
    }

    @Test public void refusesStaleBatteryAndRefreshInProgress() throws Exception {
        JSONObject stale = offer();
        stale.getJSONObject("battery").put("stale", true);
        assertFalse(new Snapshot(stale).canApplyChargeTimer(NOW));
        JSONObject aging = offer();
        aging.getJSONObject("battery").put("expires_at", NOW.toString());
        assertFalse(new Snapshot(aging).canApplyChargeTimer(NOW));
        assertFalse(new Snapshot(offer().put("refreshing", true)).canApplyChargeTimer(NOW));
    }

    @Test public void acceptsOnlyBoundedPlainServerStatusText() throws Exception {
        assertEquals("Timer saved.", PhoneApi.timerMessage(new JSONObject().put("message", "Timer saved.")));
        assertEquals("Check the car", PhoneApi.timerMessage(new JSONObject().put("message", "Check\nthe car")));
        assertEquals("", PhoneApi.timerMessage(new JSONObject().put("message", 123)));
        assertEquals("", PhoneApi.timerMessage(new JSONObject().put("message", "a".repeat(242))));
    }

    private static JSONObject offer() throws Exception {
        return new JSONObject().put("charge_timer_available", true)
                .put("updated_at", NOW.toString())
                .put("battery", new JSONObject().put("stale", false).put("expires_at", NOW.plusSeconds(1800).toString()))
                .put("forecast", new JSONObject())
                .put("plan", new JSONObject().put("start_at", "2026-12-06T01:00:00Z")
                        .put("end_at", "2026-12-06T04:00:00Z").put("valid_until", NOW.plusSeconds(7200).toString()));
    }
}
