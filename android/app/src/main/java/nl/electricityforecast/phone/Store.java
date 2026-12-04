package nl.electricityforecast.phone;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

import org.json.JSONException;
import org.json.JSONObject;

final class Store {
    private static final String SETTINGS = "connection";
    private static final String SNAPSHOT = "snapshot";
    private static final String DEVICE_TOKEN = "deviceToken";
    private static final String KEY_ALIAS = "advisor-data-v1";
    private static final String KEYSTORE = "AndroidKeyStore";
    private static final int IV_BYTES = 12;
    static final String SYNC_MESSAGE = "syncMessage";
    static final String PUSH_MESSAGE = "pushMessage";

    static SharedPreferences preferences(Context context) {
        return context.getSharedPreferences("advisor", Context.MODE_PRIVATE);
    }

    static synchronized ConnectionSettings settings(Context context) {
        try {
            String saved = read(context, SETTINGS);
            return saved == null ? null : ConnectionSettings.fromJson(new JSONObject(saved));
        } catch (JSONException | IllegalArgumentException ex) {
            return null;
        }
    }

    static synchronized void saveSettings(Context context, ConnectionSettings settings)
            throws GeneralSecurityException, IOException, JSONException {
        if (settings.equals(settings(context))) return;
        String sealed = encrypt(SETTINGS, settings.toJson().toString());
        // A new connection must never show the previous account's cached battery or plan.
        preferences(context).edit().putString(SETTINGS, sealed).remove(SNAPSHOT)
                .remove(SYNC_MESSAGE).remove(PUSH_MESSAGE).apply();
    }

    static synchronized Snapshot snapshot(Context context) {
        try {
            String saved = read(context, SNAPSHOT);
            return saved == null ? null : new Snapshot(new JSONObject(saved));
        } catch (JSONException ex) {
            return null;
        }
    }

    static synchronized void saveSnapshot(Context context, ConnectionSettings source, Snapshot snapshot)
            throws GeneralSecurityException, IOException {
        if (!source.equals(settings(context))) return;
        Snapshot previous = snapshot(context);
        if (previous != null && previous.updatedAt.isAfter(snapshot.updatedAt)) return;
        String message = snapshot.refreshing ? "The Pi is already refreshing. Check again shortly." : "";
        preferences(context).edit().putString(SNAPSHOT, encrypt(SNAPSHOT, snapshot.json.toString()))
                .putString(SYNC_MESSAGE, message).apply();
    }

    static synchronized void saveDeviceToken(Context context, String token)
            throws GeneralSecurityException, IOException {
        if (!token.equals(read(context, DEVICE_TOKEN))) {
            preferences(context).edit().putString(DEVICE_TOKEN, encrypt(DEVICE_TOKEN, token)).apply();
        }
    }

    static synchronized String deviceToken(Context context) {
        return read(context, DEVICE_TOKEN);
    }

    static synchronized void message(Context context, ConnectionSettings source, String key, String text) {
        if (source.equals(settings(context))) preferences(context).edit().putString(key, text).apply();
    }

    private static String read(Context context, String name) {
        String saved = preferences(context).getString(name, null);
        if (saved == null) return null;
        try {
            byte[] data = Base64.decode(saved, Base64.NO_WRAP);
            if (data.length < IV_BYTES + 16) return null;
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, data, 0, IV_BYTES));
            cipher.updateAAD(name.getBytes(StandardCharsets.UTF_8));
            return new String(cipher.doFinal(data, IV_BYTES, data.length - IV_BYTES), StandardCharsets.UTF_8);
        } catch (GeneralSecurityException | IOException | IllegalArgumentException ex) {
            return null;
        }
    }

    private static String encrypt(String name, String value) throws GeneralSecurityException, IOException {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key());
        cipher.updateAAD(name.getBytes(StandardCharsets.UTF_8));
        byte[] iv = cipher.getIV();
        byte[] data = cipher.doFinal(value.getBytes(StandardCharsets.UTF_8));
        return Base64.encodeToString(ByteBuffer.allocate(iv.length + data.length).put(iv).put(data).array(),
                Base64.NO_WRAP);
    }

    private static SecretKey key() throws GeneralSecurityException, IOException {
        KeyStore store = KeyStore.getInstance(KEYSTORE);
        store.load(null);
        if (store.containsAlias(KEY_ALIAS)) return (SecretKey) store.getKey(KEY_ALIAS, null);
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE);
        generator.init(new KeyGenParameterSpec.Builder(KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build());
        return generator.generateKey();
    }
}
