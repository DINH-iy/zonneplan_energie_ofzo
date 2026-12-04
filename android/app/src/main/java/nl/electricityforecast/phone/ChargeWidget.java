package nl.electricityforecast.phone;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.widget.RemoteViews;

import java.time.Instant;

public final class ChargeWidget extends AppWidgetProvider {
    private static final String REFRESH_WIDGET = "nl.electricityforecast.phone.REFRESH_WIDGET";

    @Override public void onUpdate(Context context, AppWidgetManager manager, int[] ids) {
        renderAll(context);
        SyncJob.request(context, SyncJob.STATUS);
    }

    @Override public void onReceive(Context context, Intent intent) {
        if (REFRESH_WIDGET.equals(intent.getAction())) {
            SyncJob.request(context, SyncJob.REFRESH);
        } else {
            super.onReceive(context, intent);
        }
    }

    static void renderAll(Context context) {
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        int[] widgets = manager.getAppWidgetIds(new ComponentName(context, ChargeWidget.class));
        if (widgets.length == 0) return;
        Snapshot snapshot = Store.snapshot(context);
        Instant now = Instant.now();
        String message = Store.preferences(context).getString(Store.SYNC_MESSAGE, "");
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.charge_widget);
        boolean connected = Store.settings(context) != null;
        views.setTextViewText(R.id.widget_soc, snapshot == null || snapshot.soc == null
                ? "—" : snapshot.socText());
        views.setTextViewText(R.id.widget_age, snapshot == null ? "No read yet"
                : snapshot.observedText(now, false));
        String window = snapshot == null ? "" : snapshot.chargeWindow(now);
        if (window.isEmpty()) {
            window = "No charge window yet";
            if (!connected) window = "Set up in the app";
            else if (snapshot != null && (snapshot.recommendationExpired(now)
                    || (snapshot.batteryIsStale(now) && !snapshot.stale))) window = "Tap Refresh for a new plan";
            else if (snapshot != null && snapshot.plan != null) window = snapshot.plan;
        }
        views.setTextViewText(R.id.widget_window, window);
        views.setTextViewText(R.id.widget_status, message.isEmpty() ? "Charge window" : message);
        PendingIntent open = PendingIntent.getActivity(context, 0,
                new Intent(context, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        PendingIntent refresh = PendingIntent.getBroadcast(context, 1,
                new Intent(context, ChargeWidget.class).setAction(REFRESH_WIDGET), PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.widget_content, open);
        views.setOnClickPendingIntent(R.id.widget_soc, open);
        views.setOnClickPendingIntent(R.id.widget_age, open);
        views.setOnClickPendingIntent(R.id.widget_refresh, connected ? refresh : open);
        manager.updateAppWidget(widgets, views);
    }
}
