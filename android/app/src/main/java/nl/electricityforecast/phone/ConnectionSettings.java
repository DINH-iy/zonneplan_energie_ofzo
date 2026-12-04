package nl.electricityforecast.phone;

import java.net.URI;
import java.util.Objects;

import org.json.JSONException;
import org.json.JSONObject;

final class ConnectionSettings {
    final URI origin;
    final String token;
    final String accessId;
    final String accessSecret;

    ConnectionSettings(String url, String token, String accessId, String accessSecret) {
        URI parsed;
        try {
            parsed = URI.create(url.trim());
        } catch (IllegalArgumentException ex) {
            throw new IllegalArgumentException("Enter a valid HTTPS address for the Pi.");
        }
        String path = parsed.getRawPath();
        if (!"https".equalsIgnoreCase(parsed.getScheme()) || parsed.getHost() == null
                || parsed.getRawUserInfo() != null || parsed.getRawQuery() != null
                || parsed.getRawFragment() != null || (!path.isEmpty() && !path.equals("/"))
                || parsed.getPort() > 65535 || parsed.getPort() == 0) {
            throw new IllegalArgumentException("Enter the HTTPS address only, without an API path.");
        }
        origin = URI.create("https://" + parsed.getRawAuthority());
        this.token = token.trim();
        this.accessId = accessId.trim();
        this.accessSecret = accessSecret.trim();
        if (!validHeader(this.token)) {
            throw new IllegalArgumentException("Enter the app access token without spaces.");
        }
        if (this.accessId.isEmpty() != this.accessSecret.isEmpty()
                || (!this.accessId.isEmpty() && (!validHeader(this.accessId)
                || !validHeader(this.accessSecret)))) {
            throw new IllegalArgumentException("Enter both Cloudflare fields without spaces, or leave both blank.");
        }
    }

    private static boolean validHeader(String value) {
        return !value.isEmpty() && value.length() <= 4096
                && value.chars().allMatch(character -> character >= 33 && character <= 126);
    }

    JSONObject toJson() throws JSONException {
        return new JSONObject().put("url", origin.toString()).put("token", token)
                .put("accessId", accessId).put("accessSecret", accessSecret);
    }

    static ConnectionSettings fromJson(JSONObject json) throws JSONException {
        return new ConnectionSettings(json.getString("url"), json.getString("token"),
                json.optString("accessId"), json.optString("accessSecret"));
    }

    @Override public boolean equals(Object other) {
        if (!(other instanceof ConnectionSettings)) return false;
        ConnectionSettings settings = (ConnectionSettings) other;
        return origin.equals(settings.origin) && token.equals(settings.token)
                && accessId.equals(settings.accessId) && accessSecret.equals(settings.accessSecret);
    }

    @Override public int hashCode() {
        return Objects.hash(origin, token, accessId, accessSecret);
    }
}
