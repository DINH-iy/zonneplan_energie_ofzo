package nl.electricityforecast.phone;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

import javax.net.ssl.HttpsURLConnection;

import org.json.JSONException;
import org.json.JSONObject;

final class PhoneApi {
    private static final int MAX_RESPONSE = 65536;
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

    private JSONObject request(String method, String path, byte[] body, int readTimeout)
            throws IOException, JSONException {
        HttpsURLConnection connection = (HttpsURLConnection) settings.origin.resolve(path)
                .toURL().openConnection();
        try {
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
            if (status < 200 || status >= 300) throw new HttpError(status);
            try (InputStream input = connection.getInputStream()) {
                ByteArrayOutputStream output = new ByteArrayOutputStream();
                byte[] buffer = new byte[4096];
                int count;
                while ((count = input.read(buffer)) != -1) {
                    if (output.size() + count > MAX_RESPONSE) throw new IOException("Response too large");
                    output.write(buffer, 0, count);
                }
                return new JSONObject(new String(output.toByteArray(), StandardCharsets.UTF_8));
            }
        } finally {
            connection.disconnect();
        }
    }

    static final class HttpError extends IOException {
        final int status;

        HttpError(int status) {
            super("HTTP " + status);
            this.status = status;
        }
    }
}
