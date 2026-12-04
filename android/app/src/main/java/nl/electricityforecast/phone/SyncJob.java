package nl.electricityforecast.phone;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.os.Handler;
import android.os.Looper;

import java.io.IOException;
import java.security.GeneralSecurityException;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import javax.net.ssl.SSLException;

import org.json.JSONException;

public final class SyncJob extends JobService {
    static final int STATUS = 1;
    static final int REFRESH = 2;
    static final int REGISTER_PUSH = 3;
    private static final ExecutorService EXECUTOR = Executors.newFixedThreadPool(2);
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Map<JobParameters, Future<?>> jobs = new HashMap<>();

    static void request(Context context, int job) {
        ConnectionSettings settings = Store.settings(context);
        if (settings == null) return;
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        if (scheduler.getPendingJob(job) != null) return;
        JobInfo.Builder info = new JobInfo.Builder(job, new ComponentName(context, SyncJob.class));
        if (job == REGISTER_PUSH) info.setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY);
        if (job == REFRESH) {
            Store.message(context, settings, Store.SYNC_MESSAGE, "Refreshing battery and charge plan…");
            ChargeWidget.renderAll(context);
        }
        if (scheduler.schedule(info.build()) != JobScheduler.RESULT_SUCCESS && job == REFRESH) {
            Store.message(context, settings, Store.SYNC_MESSAGE, "Android could not queue a refresh. Try again.");
            ChargeWidget.renderAll(context);
        }
    }

    @Override public boolean onStartJob(JobParameters parameters) {
        ConnectionSettings settings = Store.settings(this);
        if (settings == null) return false;
        jobs.put(parameters, EXECUTOR.submit(() -> {
            int kind = parameters.getJobId();
            boolean retry = kind == REGISTER_PUSH ? register(settings) : snapshot(settings, kind);
            main.post(() -> {
                if (jobs.remove(parameters) != null) jobFinished(parameters, retry);
                if (kind != REGISTER_PUSH) ChargeWidget.renderAll(this);
            });
        }));
        return true;
    }

    @Override public boolean onStopJob(JobParameters parameters) {
        Future<?> task = jobs.remove(parameters);
        if (task != null) task.cancel(true);
        return true;
    }

    private boolean snapshot(ConnectionSettings settings, int kind) {
        try {
            Snapshot snapshot = new PhoneApi(settings).snapshot(kind == REFRESH);
            if (!Thread.currentThread().isInterrupted()) Store.saveSnapshot(this, settings, snapshot);
        } catch (IOException | GeneralSecurityException | JSONException ex) {
            if (!Thread.currentThread().isInterrupted()) {
                Store.message(this, settings, Store.SYNC_MESSAGE, connectionError(ex));
            }
        }
        return false;
    }

    private boolean register(ConnectionSettings settings) {
        String token = Store.deviceToken(this);
        if (token == null) return false;
        try {
            new PhoneApi(settings).register(token);
            Store.message(this, settings, Store.PUSH_MESSAGE, "Push connected.");
            // A token can rotate while the previous registration is still on the wire.
            return !token.equals(Store.deviceToken(this)) || !settings.equals(Store.settings(this));
        } catch (PhoneApi.HttpError ex) {
            Store.message(this, settings, Store.PUSH_MESSAGE,
                    "Push registration failed. " + connectionError(ex));
            return false;
        } catch (IOException | JSONException ex) {
            Store.message(this, settings, Store.PUSH_MESSAGE, "Push registration pending. Open the app to retry.");
            return false;
        }
    }

    private static String connectionError(Exception ex) {
        if (ex instanceof PhoneApi.HttpError) {
            int status = ((PhoneApi.HttpError) ex).status;
            if ((status >= 300 && status < 400) || status == 401 || status == 403) {
                return "Access denied. Check the Pi token and Cloudflare settings.";
            }
            return "The Pi returned HTTP " + status + ".";
        }
        if (ex instanceof SSLException) return "The Pi's HTTPS certificate could not be verified.";
        if (ex instanceof JSONException) return "The Pi returned an unreadable update.";
        if (ex instanceof GeneralSecurityException) return "Android could not save the update securely.";
        return "The Pi is unreachable. Check the network and try again.";
    }
}
