package nl.electricityforecast.phone;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.LocalDate;

import javax.net.ssl.HttpsURLConnection;

import org.json.JSONException;
import org.json.JSONObject;

final class PhoneApi {
    private static final int MAX_RESPONSE = 65536;
    private static final int MAX_PRICE_RESPONSE = 256 * 1024;
    private final ConnectionSettings settings;

    PhoneApi(ConnectionSettings settings) {
        this.settings = settings;
    }

    Snapshot snapshot(boolean refresh) throws IOException, JSONException {
        return new Snapshot(refresh ? request("POST", "/v1/refresh", new byte[0], 60000)
                : request("GET", "/v1/status", null, 15000));
    }

    void register(String token) throws IOException, JSONException {
        byte[] body = new JSONObject().put("token", token).toString().getBytes(StandardCharsets.UTF_8);
        if (!request("PUT", "/v1/device", body, 15000).optBoolean("registered")) {
            throw new JSONException("Push registration was not confirmed");
        }
    }

    JSONObject prices(LocalDate start, int days, Cancellation cancellation)
            throws IOException, JSONException {
        return request("GET", "/v1/prices?date=" + start + "&days=" + days, null, 15000,
                MAX_PRICE_RESPONSE, cancellation);
    }

    JSONObject history(int days, Cancellation cancellation) throws IOException, JSONException {
        return request("GET", "/v1/history?days=" + days, null, 15000,
                MAX_RESPONSE, cancellation);
    }

    JSONObject accuracy(int days, int lead, Cancellation cancellation) throws IOException, JSONException {
        return request("GET", "/v1/accuracy?days=" + days + "&lead=" + lead, null, 15000,
                MAX_PRICE_RESPONSE, cancellation);
    }

    JSONObject applyChargeTimer(Instant start, Instant end) throws IOException, JSONException {
        byte[] body = new JSONObject().put("start_at", start.toString()).put("end_at", end.toString())
                .toString().getBytes(StandardCharsets.UTF_8);
        return request("POST", "/v1/charge-timer", body, 45000, MAX_RESPONSE, null, true);
    }

    private JSONObject request(String method, String path, byte[] body, int readTimeout)
            throws IOException, JSONException {
        return request(method, path, body, readTimeout, MAX_RESPONSE, null);
    }

    private JSONObject request(String method, String path, byte[] body, int readTimeout,
                               int maxResponse, Cancellation cancellation) throws IOException, JSONException {
        return request(method, path, body, readTimeout, maxResponse, cancellation, false);
    }

    private JSONObject request(String method, String path, byte[] body, int readTimeout, int maxResponse,
                               Cancellation cancellation, boolean chargeTimer) throws IOException, JSONException {
        HttpsURLConnection connection = (HttpsURLConnection) settings.origin.resolve(path)
                .toURL().openConnection();
        try {
            if (cancellation != null) cancellation.attach(connection);
            // A configured Access login page may redirect. Credentials only go to the entered host.
            connection.setInstanceFollowRedirects(false);
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(readTimeout);
            connection.setUseCaches(false);
            connection.setRequestMethod(method);
            connection.setRequestProperty("Accept", "application/json");
            connection.setRequestProperty("Authorization", "Bearer " + settings.token);
            if (!settings.accessId.isEmpty()) {
                connection.setRequestProperty("CF-Access-Client-Id", settings.accessId);
                connection.setRequestProperty("CF-Access-Client-Secret", settings.accessSecret);
            }
            if (body != null) {
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(body.length);
                try (OutputStream output = connection.getOutputStream()) {
                    output.write(body);
                }
            }
            int status = connection.getResponseCode();
            if (status < 200 || status >= 300) {
                String detail = chargeTimer && (status == 409 || status == 503) ? timerError(connection, status) : "";
                throw new HttpError(status, detail);
            }
            try (InputStream input = connection.getInputStream()) {
                return readJson(input, maxResponse);
            }
        } finally {
            connection.disconnect();
            if (cancellation != null) cancellation.detach(connection);
        }
    }

    private static String timerError(HttpsURLConnection connection, int status) {
        try (InputStream input = connection.getErrorStream()) {
            if (input == null) return "";
            JSONObject reply = readJson(input, 8192);
            String expected = status == 409 ? "conflict" : "unavailable";
            return expected.equals(reply.optString("status")) ? timerMessage(reply) : "";
        } catch (IOException | JSONException ex) {
            return "";
        }
    }

    static String timerMessage(JSONObject reply) {
        Object value = reply.opt("message");
        if (!(value instanceof String)) return "";
        String text = ((String) value).replaceAll("\\p{C}", " ").trim();
        return text.length() <= 240 ? text : "";
    }

    private static JSONObject readJson(InputStream input, int maxResponse) throws IOException, JSONException {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int count;
        while ((count = input.read(buffer)) != -1) {
            if (output.size() + count > maxResponse) throw new IOException("Response too large");
            output.write(buffer, 0, count);
        }
        return new JSONObject(new String(output.toByteArray(), StandardCharsets.UTF_8));
    }

    static final class Cancellation {
        private HttpsURLConnection active;
        private boolean cancelled;

        synchronized void attach(HttpsURLConnection connection) throws InterruptedIOException {
            if (cancelled) throw new InterruptedIOException("Request cancelled");
            active = connection;
        }

        synchronized void detach(HttpsURLConnection connection) {
            if (active == connection) active = null;
        }

        void cancel() {
            HttpsURLConnection connection;
            synchronized (this) {
                cancelled = true;
                connection = active;
            }
            if (connection != null) connection.disconnect();
        }
    }

    static final class HttpError extends IOException {
        final int status;
        final String detail;

        HttpError(int status, String detail) {
            super("HTTP " + status);
            this.status = status;
            this.detail = detail;
        }
    }
}
