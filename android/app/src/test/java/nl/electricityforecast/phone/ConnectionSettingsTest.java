package nl.electricityforecast.phone;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertThrows;

import org.junit.Test;

public class ConnectionSettingsTest {
    @Test public void acceptsOriginAndNormalizesEndpoint() {
        ConnectionSettings settings = new ConnectionSettings("https://prices.example.com:8443/",
                "pi-token", "id.access", "secret");
        assertEquals("https://prices.example.com:8443/v1/status",
                settings.origin.resolve("/v1/status").toString());
    }

    @Test public void rejectsUnsafeOrAmbiguousEndpoints() {
        for (String url : new String[]{"http://prices.example.com", "https:prices.example.com",
                "https://someone@prices.example.com", "https://prices.example.com/api",
                "https://prices.example.com/?auth=abc", "https://prices.example.com/#fragment",
                "https://prices.example.com:65536"}) {
            assertThrows(IllegalArgumentException.class,
                    () -> new ConnectionSettings(url, "pi-token", "", ""));
        }
    }

    @Test public void rejectsIncompleteOrMultilineCredentials() {
        assertThrows(IllegalArgumentException.class,
                () -> new ConnectionSettings("https://prices.example.com", "pi\ntoken", "", ""));
        assertThrows(IllegalArgumentException.class,
                () -> new ConnectionSettings("https://prices.example.com", "pi-token", "id.access", ""));
    }
}
