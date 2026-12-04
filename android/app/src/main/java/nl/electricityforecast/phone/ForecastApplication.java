package nl.electricityforecast.phone;

import android.app.Application;

import com.google.firebase.FirebaseApp;

import org.json.JSONException;
import org.json.JSONObject;

public final class ForecastApplication extends Application {
    private static final String FIREBASE_CLIENT = "firebase_client";
    private volatile boolean pushReady;

    @Override public void onCreate() {
        super.onCreate();
        String saved = Store.preferences(this).getString(FIREBASE_CLIENT, "");
        try {
            if (!saved.isEmpty()) initialize(FirebaseConfig.restore(new JSONObject(saved)));
            else if (!getString(R.string.firebase_app_id).isEmpty()) {
                FirebaseConfig config = new FirebaseConfig(getString(R.string.firebase_app_id),
                        getString(R.string.firebase_api_key), getString(R.string.firebase_project_id),
                        getString(R.string.firebase_sender_id));
                initialize(config);
                // Keep the pairing if a later signed update has no bundled Firebase configuration.
                Store.preferences(this).edit().putString(FIREBASE_CLIENT, config.save().toString()).apply();
            }
        } catch (JSONException | IllegalArgumentException ignored) {
            // The import button remains available when the stored configuration cannot be used.
        }
    }

    private void initialize(FirebaseConfig config) {
        FirebaseApp.initializeApp(this, config.options());
        pushReady = true;
    }

    void setUpPush(FirebaseConfig config) throws JSONException {
        if (pushReady) return;
        String saved = config.save().toString();
        initialize(config);
        Store.preferences(this).edit().putString(FIREBASE_CLIENT, saved)
                .putString(Store.PUSH_MESSAGE, getString(R.string.setting_up_push)).apply();
        PushService.sync(this);
    }

    boolean pushConfigured() {
        return pushReady;
    }
}
