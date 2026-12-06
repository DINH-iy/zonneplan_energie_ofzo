# Android charging advisor

The Android app shows the last Polestar battery reading, the recommended charging window and target, and all-in Zonneplan prices. Under **Prices → 7 days**, each row shows the day's cheapest charging window and its average price or indicative range. Tap a day to open its chart. Tap or drag across a bar to see that quarter-hour's time and published price or estimated range. **Trends** shows recorded daily prices and available forecast errors across 7, 30 or 90 days. The home-screen widget shows the battery and charging recommendation with a **Refresh** button. Remote refresh reads the car through the Polestar connection already configured on the Pi. If the car last reported an old reading, the app shows that reading's age and the planner withholds its battery-based target when the reading expires.

The Pi sends push notifications for the 15:30 Amsterdam daily update, the Sunday 18:00 outlook, qualifying cheap windows and repeated fetch failures. [Firebase Cloud Messaging](https://firebase.google.com/products/cloud-messaging/) has no per-message fees. The phone needs an internet connection and Google Play services for push delivery. A user can verify the seven-day outlook and widget without Firebase once the HTTPS connection is configured.

## 1. Start the private API on the Pi

Update the project checkout and run `bash setup.sh` from it. The installer leaves the current configuration, database and logs in place. Generate an app-specific key, then open the installed configuration.

```bash
openssl rand -hex 32
sudo nano /opt/electricity-forecast/.env
```

Paste that value after `PHONE_API_TOKEN=`. Keep it private. Set `NOTIFICATION_CHANNEL=off` until the phone and Firebase are paired. Start the separate API service and check that requests without the phone key get HTTP 401.

```bash
sudo systemctl enable --now electricity-phone-api.service
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:8788/v1/status
```

## 2. Connect through Cloudflare

Use a dedicated hostname, for example `charge.dinnyvanhuizen.com`. Choose an existing tunnel with a connector on the Pi. The `127.0.0.1` address below is relative to that connector. If your existing tunnels run on another computer, create a separate tunnel whose connector runs on the Pi.

1. In Cloudflare Zero Trust, create a [service token](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/) for this phone, with an expiry you can track. Save the **Client ID** and **Client Secret** privately.
2. Under **Access controls → Applications**, add a [self-hosted application](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/) for the full hostname. Add a **Service Auth** policy whose **Include** rule selects that specific service token. Enable the **401 response for Service Auth policies** setting if shown.
3. Add a [published application route](https://developers.cloudflare.com/tunnel/get-started/) to the Pi tunnel for the same hostname, with origin `http://127.0.0.1:8788`. Under the route's origin settings, enable [Protect with Access](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#access) and select the Access application audience.
4. Open `https://charge.dinnyvanhuizen.com/v1/status` in a browser before pairing. Cloudflare should deny access or request authorization. No Polestar data should appear.

The phone sends the Cloudflare credentials and the Pi's app-specific key over HTTPS on each request. This lets **Refresh** work on school Wi-Fi or mobile data without connecting a phone VPN or opening a new inbound port on your router. A dedicated route keeps setup scoped to this app.

## 3. Build, install, and pair the Android app

Install the project's APK on your phone. To build an APK from source, open the `android/` directory in Android Studio, install Android SDK 36 if prompted, and use JDK 17 or newer. From that directory, run `gradlew.bat assembleDebug` on Windows or `./gradlew assembleDebug` on Linux. The resulting APK is `app/build/outputs/apk/debug/app-debug.apk`.

In the app's settings, enter the HTTPS address of the Cloudflare hostname, the value of `PHONE_API_TOKEN` and the two Cloudflare service token values. Save and tap **Refresh** once, then test on mobile data. To place the widget, long-press a blank part of your Android home screen, choose **Widgets**, and select **Electricity Forecast**.

**Next charge** shows the first planned session, its elapsed time, target battery level and estimated energy cost. The plan considers your driving schedule, a minimum continuous hour of charging and the configured charger power. **Prices → 7 days** shows the cheapest market window per day at the configured length. **Accuracy** overlays the original forecast and published quarter-hour prices for complete days. Choose how many days ahead the guess was made and which delivery day to inspect.

## 4. Turn on push notifications

1. In the [Firebase Console](https://console.firebase.google.com/), create a project on the free Spark plan. Register the Android package `nl.electricityforecast.phone` and download `google-services.json`. Copy it to your phone's Downloads folder. [Android registration](https://firebase.google.com/docs/android/setup)
2. In **Electricity Forecast**, tap **Set up notifications → Choose file** and open `google-services.json` from Downloads. You can also use **Paste JSON** with the text from that file. Tap **Enable notifications** if shown. The app can register when its Pi connection is saved and working.
3. In the same Firebase project, go to **Project settings → Service accounts → Generate new private key**. This is the separate server credential. Copy it to the Pi through a private transfer and use the commands below to install it. Remove any staging copy after installation. [FCM HTTP v1 setup](https://firebase.google.com/docs/cloud-messaging/send/v1-api)

```bash
sudo install -d -o root -g electricity-forecast -m 750 /opt/electricity-forecast/secrets
sudo install -o root -g electricity-forecast -m 640 /path/to/firebase-service-account.json \
  /opt/electricity-forecast/secrets/firebase-service-account.json
sudo nano /opt/electricity-forecast/.env
```

Set these values in `.env`, then restart the forecaster and enable the push worker. The Firebase private key stays on the Pi.

```dotenv
NOTIFICATION_CHANNEL=android
FCM_SERVICE_ACCOUNT_FILE=/opt/electricity-forecast/secrets/firebase-service-account.json
```

```bash
sudo systemctl restart electricity-forecast.service
sudo systemctl enable --now electricity-phone-push.service
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/phone_push.py --send-test
```

Open the app and save its connection settings before sending the test so it can register this phone for delivery. Pairing another phone replaces the previous push recipient. If you change the Cloudflare token, save the replacement in the app. If you change the app-specific key in `.env`, restart `electricity-phone-api.service` and save the new key in the app.

```bash
sudo journalctl -u electricity-phone-api.service -u electricity-phone-push.service -n 50 --no-pager
```

## 5. Optional Polestar charge timer

The **Apply next window** button uses the unofficial Polestar client for the car's daily AC timer. This is separate from the Data Portal read connection. On a Pi with Python 3.12 or newer, install the optional client with the app's Python environment.

```bash
sudo /opt/electricity-forecast/.venv/bin/python -m pip install -r /opt/electricity-forecast/requirements-polestar-timer.txt
sudo nano /opt/electricity-forecast/.env
```

Set `POLESTAR_TIMER_ENABLED=1`, `POLESTAR_TIMER_EMAIL`, and `POLESTAR_TIMER_PASSWORD` in the Pi's private `.env`. Use the regular Polestar account. If it lists several cars, set `POLESTAR_TIMER_VIN` to select one. The library may require a sign-in through the official Polestar site first if the account requests a one-time code. [Unofficial Polestar client release](https://github.com/kildahldev/unofficial-polestar-api/releases/tag/v0.3.3)

```bash
sudo systemctl restart electricity-phone-api.service
```

Refresh the Android app, confirm the date and times, and look for the result of reading the schedule back. A different active timer blocks the change. The car's timer repeats daily and applies wherever it uses AC charging. The Pi attempts to restore the prior disabled timer after the selected window if the times still match. If the Pi or car is offline, the timer can repeat. Use **Opladen** in the official Polestar app to see or change it directly. [Polestar charging FAQ](https://www.polestar.com/nl/support/faq/home-charging/)
