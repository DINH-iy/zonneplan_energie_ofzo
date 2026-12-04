package nl.electricityforecast.phone;

import android.app.Application;

import com.google.firebase.FirebaseApp;
import com.google.firebase.FirebaseOptions;

public final class ForecastApplication extends Application {
    @Override public void onCreate() {
        super.onCreate();
        if (!pushConfigured()) return;
        FirebaseOptions options = new FirebaseOptions.Builder()
                .setApplicationId(getString(R.string.firebase_app_id))
                .setApiKey(getString(R.string.firebase_api_key))
                .setProjectId(getString(R.string.firebase_project_id))
                .setGcmSenderId(getString(R.string.firebase_sender_id))
                .build();
        FirebaseApp.initializeApp(this, options);
    }

    boolean pushConfigured() {
        return !getString(R.string.firebase_app_id).isEmpty();
    }
}
