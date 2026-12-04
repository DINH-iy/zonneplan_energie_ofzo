package nl.electricityforecast.phone;

import com.google.firebase.FirebaseOptions;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.regex.Pattern;

/** Extracts the public Android app identifiers from Firebase's client configuration. */
final class FirebaseConfig {
    private static final Pattern IDENTIFIER = Pattern.compile("[A-Za-z0-9_:\\-]{1,256}");
    private final String appId;
    private final String apiKey;
    private final String project;
    private final String sender;

    FirebaseConfig(String appId, String apiKey, String project, String sender) throws JSONException {
        for (String value : new String[]{appId, apiKey, project, sender}) {
            if (!IDENTIFIER.matcher(value).matches()) {
                throw new JSONException("Invalid Firebase client configuration");
            }
        }
        this.appId = appId;
        this.apiKey = apiKey;
        this.project = project;
        this.sender = sender;
    }

    static FirebaseConfig selectAndroidApp(JSONObject config, String packageName) throws JSONException {
        if (config.has("private_key")) {
            throw new JSONException("A server key cannot configure the phone");
        }
        JSONObject project = config.getJSONObject("project_info");
        JSONArray clients = config.getJSONArray("client");
        for (int i = 0; i < clients.length(); i++) {
            JSONObject client = clients.getJSONObject(i);
            JSONObject info = client.getJSONObject("client_info");
            JSONObject android = info.optJSONObject("android_client_info");
            if (android != null && packageName.equals(android.optString("package_name"))) {
                String apiKey = client.getJSONArray("api_key").getJSONObject(0).getString("current_key");
                return new FirebaseConfig(info.getString("mobilesdk_app_id"), apiKey,
                        project.getString("project_id"), project.getString("project_number"));
            }
        }
        throw new JSONException("Firebase configuration has no matching Android app");
    }

    static FirebaseConfig restore(JSONObject saved) throws JSONException {
        return new FirebaseConfig(saved.getString("appId"), saved.getString("apiKey"),
                saved.getString("project"), saved.getString("sender"));
    }

    JSONObject save() throws JSONException {
        // Only persist the four identifiers the SDK needs, never the imported file.
        return new JSONObject().put("appId", appId).put("apiKey", apiKey)
                .put("project", project).put("sender", sender);
    }

    FirebaseOptions options() {
        return new FirebaseOptions.Builder().setApplicationId(appId).setApiKey(apiKey)
                .setProjectId(project).setGcmSenderId(sender).build();
    }
}
