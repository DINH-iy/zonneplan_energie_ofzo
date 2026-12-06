package nl.electricityforecast.phone;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;

import java.io.IOException;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import org.json.JSONException;
import org.json.JSONObject;

/** Keeps one explicitly confirmed write in flight, even if Android recreates the screen. */
final class ChargeTimerAction {
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();
    private static final Set<Runnable> LISTENERS = new HashSet<>();
    private static ChargeTimerAction current;

    private final ConnectionSettings settings;
    private final Instant start;
    private final Instant end;
    private boolean pending = true;
    private boolean submitted;
    private String message = "";

    private ChargeTimerAction(ConnectionSettings settings, Instant start, Instant end) {
        this.settings = settings;
        this.start = start;
        this.end = end;
    }

    // Activity and MAIN invoke these methods on the UI thread.
    static void listen(Runnable callback) { LISTENERS.add(callback); }
    static void unlisten(Runnable callback) { LISTENERS.remove(callback); }

    static boolean blocked(ConnectionSettings settings, Snapshot snapshot) {
        return current != null && (current.pending || (current.submitted && current.matches(settings, snapshot)));
    }

    static String message(Context context, ConnectionSettings settings, Snapshot snapshot) {
        if (current == null || !current.matches(settings, snapshot)) return "";
        return current.pending ? context.getString(R.string.charge_timer_saving) : current.message;
    }

    static void submit(Context context, ConnectionSettings settings, Snapshot snapshot) {
        if (blocked(settings, snapshot)) return;
        Context app = context.getApplicationContext();
        ChargeTimerAction action = new ChargeTimerAction(settings, snapshot.chargeStarts, snapshot.chargeEnds);
        current = action;
        changed();
        EXECUTOR.execute(() -> action.request(app));
    }

    private boolean matches(ConnectionSettings active, Snapshot snapshot) {
        return settings.equals(active) && snapshot != null
                && start.equals(snapshot.chargeStarts) && end.equals(snapshot.chargeEnds);
    }

    private void request(Context context) {
        try {
            JSONObject reply = new PhoneApi(settings).applyChargeTimer(start, end);
            int fallback;
            switch (reply.optString("status")) {
                case "verified":
                    fallback = R.string.charge_timer_verified;
                    break;
                case "already_saved":
                    fallback = R.string.charge_timer_already_saved;
                    break;
                case "unverified":
                    fallback = R.string.charge_timer_unverified;
                    break;
                default:
                    throw new JSONException("Unrecognized charge timer status");
            }
            String detail = PhoneApi.timerMessage(reply);
            complete(true, detail.isEmpty() ? context.getString(fallback) : detail);
        } catch (PhoneApi.HttpError error) {
            int status = error.status;
            if (status == 409 || status == 503) {
                int fallback = status == 409 ? R.string.charge_timer_conflict : R.string.charge_timer_unavailable;
                complete(false, error.detail.isEmpty() ? context.getString(fallback) : error.detail);
            } else if (status == 401 || status == 403 || (status >= 300 && status < 400)) {
                complete(false, context.getString(R.string.charge_timer_denied));
            } else {
                complete(true, context.getString(R.string.charge_timer_unverified));
            }
        } catch (IOException | JSONException ex) {
            // A lost response can follow a successful write. Do not retry it automatically.
            complete(true, context.getString(R.string.charge_timer_unverified));
        }
    }

    private void complete(boolean submitted, String message) {
        MAIN.post(() -> {
            this.submitted = submitted;
            this.message = message;
            pending = false;
            changed();
        });
    }

    private static void changed() {
        for (Runnable listener : new ArrayList<>(LISTENERS)) listener.run();
    }
}
