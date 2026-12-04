package nl.electricityforecast.phone;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;

import com.google.firebase.messaging.FirebaseMessaging;
import com.google.firebase.messaging.FirebaseMessagingService;
import com.google.firebase.messaging.RemoteMessage;

import java.io.IOException;
import java.security.GeneralSecurityException;
import java.util.Map;

public final class PushService extends FirebaseMessagingService {
    private static final String CHANNEL = "price_updates";

    static void sync(Context context) {
        Context app = context.getApplicationContext();
        if (!((ForecastApplication) app).pushConfigured()) return;
        if (Store.settings(app) == null) return;
        FirebaseMessaging.getInstance().getToken().addOnSuccessListener(value -> saveToken(app, value))
                .addOnFailureListener(error -> {
                    ConnectionSettings settings = Store.settings(app);
                    if (settings != null) {
                        Store.message(app, settings, Store.PUSH_MESSAGE,
                                "Could not reach Firebase. Open the app to retry.");
                    }
                });
    }

    @Override public void onNewToken(String token) {
        saveToken(this, token);
    }

    private static void saveToken(Context context, String token) {
        try {
            Store.saveDeviceToken(context, token);
            SyncJob.request(context, SyncJob.REGISTER_PUSH);
        } catch (GeneralSecurityException | IOException ex) {
            ConnectionSettings settings = Store.settings(context);
            if (settings != null) {
                Store.message(context, settings, Store.PUSH_MESSAGE, "Android could not save the push connection.");
            }
        }
    }

    @SuppressLint("MissingPermission") // Runtime permission is checked immediately before delivery.
    @Override public void onMessageReceived(RemoteMessage message) {
        if (Store.settings(this) == null) return;
        SyncJob.request(this, SyncJob.STATUS);
        Map<String, String> data = message.getData();
        String title = data.get("title");
        String body = data.get("body");
        if (message.getNotification() != null) {
            if (title == null) title = message.getNotification().getTitle();
            if (body == null) body = message.getNotification().getBody();
        }
        if (body == null || body.trim().isEmpty()) return;
        NotificationManager manager = getSystemService(NotificationManager.class);
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) return;
        if (!manager.areNotificationsEnabled()) return;
        manager.createNotificationChannel(new NotificationChannel(CHANNEL,
                getString(R.string.channel_name), NotificationManager.IMPORTANCE_DEFAULT));
        PendingIntent open = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP),
                PendingIntent.FLAG_IMMUTABLE);
        Notification notification = new Notification.Builder(this, CHANNEL)
                .setSmallIcon(R.drawable.ic_forecast)
                .setContentTitle(title == null || title.trim().isEmpty() ? getString(R.string.app_name) : title)
                .setContentText(body)
                .setStyle(new Notification.BigTextStyle().bigText(body))
                .setContentIntent(open).setVisibility(Notification.VISIBILITY_PRIVATE)
                .setOnlyAlertOnce(true).setAutoCancel(true).build();
        String key = data.get("message_key");
        manager.notify(key == null ? body.hashCode() : key.hashCode(), notification);
    }
}
