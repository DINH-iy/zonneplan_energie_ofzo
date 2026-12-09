# Electricity forecasts + Polestar charging advisor

A headless Python app for Raspberry Pi 4/5. It collects **Zonneplan all-in import prices (€/kWh)**, builds seven-day estimates, and learns from new data. The optional Android app shows your Polestar battery, charging plan, an interactive quarter-hour price chart and historical trends. The app uses the public Zonneplan price feed without a Zonneplan login.

## What you get

- Daily at **15:30 Europe/Amsterdam**: tomorrow's best configurable charging window, most expensive hour, yesterday's model error, and optional car charging recommendations.
- At most one cheap-window alert per local day: a window starting within two hours and wholly inside the next 24 hours, whose average upper estimate is below the cheapest 15% of the previous 30 complete days. Alerts start only after that history exists.
- Sunday at **18:00**: all seven days of the outlook, including each day's average and cheapest charging window. It also shows how far-ahead estimates performed once enough days can be scored.
- After three consecutive days of failed price or weather fetches: an alert through the selected notification channel. Pending Android and WhatsApp messages retry until they expire.
- SQLite history, forecast snapshots, daily MAE/interval coverage and model comparison logs. Published price rows are explicitly distinguished from model estimates.

All ordinary days have 96 quarter-hour intervals. Amsterdam spring/autumn clock changes have **92/100** intervals. Storage uses UTC timestamps. Schedules, days, lags and messages use Europe/Amsterdam. Window labels include timezone abbreviations when the clock changes or a local hour repeats.

## Raspberry Pi installation

Use **64-bit Raspberry Pi OS Bookworm or newer**, Python 3.10+, internet access and an accurate system clock. A Pi 4/5 with 2 GB+ RAM is suitable; the service limits itself to one numerical CPU thread and 768 MB. Initial backtests may take a few minutes; actual Pi performance has not been measured. An SSD is preferable for long-running data collection.

```bash
git clone https://github.com/DINH-iy/zonneplan_energie_ofzo.git
cd zonneplan_energie_ofzo
bash setup.sh
sudo nano /opt/electricity-forecast/.env
```

The installer creates a dedicated unprivileged user, copies the app to `/opt/electricity-forecast`, installs dependencies into a virtual environment and installs the systemd units. It preserves existing data and secrets.

## Android app, widget and notifications

Follow the [Android setup guide](ANDROID.md) to connect the app to your Pi, add the Polestar widget and receive free push notifications. The app can refresh in the background through a dedicated Cloudflare Tunnel hostname protected by Cloudflare Access.

## Optional WhatsApp notifications

Register your sender, create the approved templates, and configure the Pi by following [the WhatsApp setup guide](WHATSAPP.md). Text `start` once to enable scheduled updates. Send `charge` or `forecast` whenever you want an update. Set `NOTIFICATION_CHANNEL=off` while completing setup if you want to collect prices with messaging paused.

## Optional legacy Discord webhook

Set `NOTIFICATION_CHANNEL=discord` to use the previous webhook instead of WhatsApp.

1. In your Discord server, open the destination text channel's settings.
2. Select **Integrations → Webhooks → New Webhook**, choose the channel and copy its webhook URL. You need permission to manage webhooks.
3. In `/opt/electricity-forecast/.env`, set `DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...`.
4. Save the file. Keep this URL secret: anyone who has it can post to that webhook. `.env` is excluded from Git.

Test, fetch your first prices and start the service:

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python /opt/electricity-forecast/main.py --test-discord
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python /opt/electricity-forecast/main.py --once
sudo systemctl enable --now electricity-forecast.service
sudo systemctl status electricity-forecast.service
```

The app runs on boot, restarts after a crash, catches routine job/network errors and retries incomplete fetches hourly after 15:30. A fresh install also fetches immediately. A startup before 15:30 still runs the scheduled job later. If the Pi was off at 15:30, it runs when restarted that day. The seven-day forecast is generated daily, beginning tomorrow in Amsterdam time. The daily message focuses on tomorrow, and the Sunday message shows the full outlook.

Preview the weekly message on the Pi at any time:

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/main.py --weekly-preview
```

After changing `.env`:

```bash
sudo systemctl restart electricity-forecast
journalctl -u electricity-forecast -n 50 --no-pager
sudo tail -n 50 /opt/electricity-forecast/logs/app.log
```

### Check the Pi's internet connection

Run these commands on the Pi. `ip route` should show a `default` route, `getent` should print IP addresses, and both API checks should print HTTP 200.

```bash
ip route
getent hosts epexprijzen.nl api.open-meteo.com
curl -fsS --max-time 15 -o /dev/null -w 'Zonneplan HTTP %{http_code}\n' \
  'https://epexprijzen.nl/api/v1/prices/zonneplan/quarterly'
curl -fsS --max-time 15 -o /dev/null -w 'Open-Meteo HTTP %{http_code}\n' \
  'https://api.open-meteo.com/v1/forecast?latitude=52.37&longitude=5.21&hourly=temperature_2m'
```

If the domains resolve but `curl` fails, its error distinguishes a connection timeout or certificate problem from an HTTP error. If `curl` is missing, install it with `sudo apt install curl` when the Pi is online.

`logs/app.log` rotates at 2 MB with three backups. SQLite uses WAL, NORMAL synchronization and batched writes; idle ticks do not save heartbeat records. NORMAL mode can lose the latest transaction after power loss; it protects database consistency. Use a reliable power supply. Data files and forecast history grow over time (roughly hundreds of thousands of forecast rows per year); keep the data directory when upgrading.

## Your Polestar 2 commute

Configured defaults:

| Setting | Value |
| --- | --- |
| Car | 2021 Polestar 2 Dual Motor |
| Usable battery | **75 kWh estimate**; adjust for your car/degradation |
| Home AC charger | **10.6 kW** |
| Charging efficiency | 90%, configurable |
| Route | Van der Valk Hotel Almere ↔ Columbuslaan 540, 3526 EP Utrecht |
| Distance | **65 km each way placeholder**, replace with your actual route/odometer distance |
| Days | Monday–Friday assumed |
| Leave home / return home | **07:30 estimate** for your 08:50 arrival / 18:00 return |
| School arrival / departure | 08:50 / 17:00 estimate |
| Base consumption | 22 kWh/100 km estimate |
| Home arrival reserve / charge cap | 5% / 90% in the example configuration |

Confirm the distance, battery capacity and commute times in `.env`. Set `RESERVE_SOC=5` if an existing installation still specifies a higher reserve. Set `COMMUTE_OUTBOUND_KM` and `COMMUTE_RETURN_KM` for different route distances or use `COMMUTE_ONE_WAY_KM` for both. One mapped route was about 44.7 km out and 46.8 km back. Use your odometer if you drive a different route. `SCHOOL_ARRIVAL_TIME` and `SCHOOL_DEPARTURE_TIME` accept minute precision. The two home times use quarter hours. [OpenStreetMap routing](https://routing.openstreetmap.de/about.html)

One daily no-key weather request covers three parts of the commute. The two legs use the temperature, precipitation and headwind or tailwind forecast for the hours you are driving. During a weather outage the planner can use the Almere forecast and then a conservative cold-weather estimate. The battery figure shown for arriving home without charging includes a 10% energy margin. [Open-Meteo forecast API](https://open-meteo.com/en/docs)

When a Polestar reading is old, text `charge 42` in WhatsApp, replacing 42 with the dashboard value. For a terminal-only fallback:

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python /opt/electricity-forecast/main.py --soc 42 --car-plan
```

Manual readings expire after 12 hours by default. For automatic readings, connect to the Polestar Data Portal below. A stale report includes the last known battery percentage and its measurement time when requested in WhatsApp.

The seven-day optimizer chooses one-hour-or-longer sessions using the charger rate, efficiency, battery cap and commute times. If the estimated battery when you get home stays at or above 5%, the optimizer can wait until after that commute for cheaper power. If the estimate drops below the floor, it budgets both legs and the reserve before you leave. While the schedule indicates the car is parked at home, it can wait below the reserve for a better price. Refresh if the battery reading predates a scheduled trip that has already passed. Future uncertainty adds `0.25 × (p90 − p10)` to the planning price. Recommendations list estimated grid kWh, cost and target battery level. A partial quarter may require stopping early.

Set `MAX_SOC=100` if you want the planner allowed to recommend a full battery ahead of costly days; otherwise it always respects the 90% cap. A full battery still cannot cover arbitrarily many commutes: energy needs and capacity take priority over price. The plan reports infeasibility if the commute and reserve cannot be met. For preconditioning, use the car's own departure timer; this app does not control cabin/battery heating.

With the Polestar Data Portal connected, the Pi automatically checks for fresh battery readings near the start and end of both drives. It matches the battery drop on both legs against the weather estimate available that morning. The portal provides battery snapshots. The commute is inferred from the schedule and can only be used when the readings line up and show no evidence of charging. If reads are missing, stale or indicate charging, the day is skipped. After five usable commute days, a bounded correction gradually adapts the forecast to your car. Set `COMMUTE_LEARNING=0` to stop the automatic collection and calibration.

The SQLite database keeps the route forecasts, recent battery readings and accepted samples. The learner drops raw battery readings older than seven days and uses up to 40 recent samples from the past 90 days. The Pi never sends a car command to collect these readings.

You can also adapt the starting consumption estimate from a measured trip:

```bash
# Example only: 130 km consumed 29 battery kWh.
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python /opt/electricity-forecast/main.py --trip 130 29
```

The manual command uses an 80/20 moving average. Use representative mild-weather measurements because the weather corrections apply separately. Updating the starting consumption estimate starts a new automatic calibration for that baseline.

### Automatic battery readings from the Polestar Data Portal

For eligible EU/EEA cars, the Pi can read the battery directly from the [Polestar Data Portal](https://data-portal.polestar.com/). Home Assistant is optional. The Zonneplan and weather feeds keep using the same public APIs.

1. Sign in to the portal with the Polestar ID linked to your car. Open **Data Portal API → Credential** and create a credential with battery telemetry access (`pdp-telemetry/battery`). Select your car if asked.
2. Copy the **App client ID**, **Client secret**, and **Expected x-client-id header** (the account ID). If the credential lists more than one car, set `POLESTAR_VIN` to yours.
3. Use `sudo nano /opt/electricity-forecast/.env` on the Pi and set these entries. Keep the values private.

```dotenv
POLESTAR_CLIENT_ID=
POLESTAR_CLIENT_SECRET=
POLESTAR_ACCOUNT_ID=
POLESTAR_VIN=
```

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/main.py --car-status
sudo systemctl restart electricity-forecast
```

The status command shows the battery percentage and when the car measured it. Range, charging status and time to full are displayed when the car reports them. The portal may give the last reading the car uploaded while parked. The app checks the measurement age against `SOC_MAX_AGE_HOURS` and will request a fresh manual reading when needed. Check the credential's expiry date in the portal and replace it before it expires.

### Alternative automatic readings from Home Assistant

If you later connect your car to Home Assistant using a maintained Polestar integration, set:

```dotenv
HA_URL=http://homeassistant.local:8123
HA_TOKEN=your_home_assistant_long_lived_access_token
HA_SOC_ENTITY=sensor.your_actual_polestar_battery_entity
# Optional; use actual entity IDs from your installation:
HA_CHARGING_ENTITY=
HA_RANGE_ENTITY=
```

Entity names vary. The app reads state via the [Home Assistant REST API](https://developers.home-assistant.io/docs/api/rest/) and uses Home Assistant's `last_updated` in this mode. Car state is read when you request it or when a charge plan is built. When multiple ways to read the battery are configured, the latest usable reading wins.

## Learning and honest uncertainty

1. Fetch today + tomorrow prices from **only** `https://epexprijzen.nl/api/v1/prices/zonneplan/quarterly`. Store the `t` timestamp and `price` as provided. Never add tax/VAT or convert from €/MWh. Negative prices remain valid. Missing quarters are not interpolated into training labels.
2. Fetch hourly temperature, wind (m/s), shortwave radiation and cloud cover at 52.37, 5.21 for Almere. Separate public batches fetch regional weather for the price model and route weather for the commute. Nine UTC forecast days cover the seven full Amsterdam days starting tomorrow. Hourly values are carried across four quarters, and forecast versions are retained by issue time. [Open-Meteo](https://open-meteo.com/en/docs)
3. Score yesterday's blind prediction for today once Zonneplan quotes cover the full delivery day. Measure average absolute error and interval coverage. Catch up on older days when their data exists. The daily message uses the score for today, and the historical view uses completed delivery days.
4. Retrain on available history **through today**; tomorrow's published prices are saved for advice but excluded from training targets until tomorrow. This prevents an artificially perfect next-day score.
5. Predict seven full local days beginning tomorrow. The model uses calendar data, same-quarter price lags, Almere weather and, when the regional model wins validation, the three regional weather features below. Multi-day lag features recurse through earlier predicted days. Missing features use the model's native missing-value handling.
6. Publish advice with actual published prices taking precedence. The independent blind model series is retained for honest scoring.

**Cold start.** The app initially uses same-quarter historical lags. The rough range applies a margin based on observed price spread and grows further into the week. Without any prices, no usable forecast is issued.

With roughly **28 complete collected price days**, the app can evaluate a candidate against its incumbent on **14 rolling-origin validation days**. A historical import can supply the earlier training history. Each fold replays the previous day's 15:30 Amsterdam run using weather snapshots and quotes available by that minute. It uses published rates as inputs for later forecast days, scores the unpublished quarters, and weights each available lead equally. Only p50 is trained during comparison. Both models are refitted at each origin. Lower mean absolute error wins and ties keep the incumbent. This replay tracks quote availability using first-seen timestamps. A quote revised in place can differ from its original value, so the reports based on stored live forecasts provide a separate check.

### Optional 2026 training history

Zonneplan billed all customers by the quarter-hour from 1 August 2026. A one-time import can reconstruct those tariffs using [Enfy's confirmed market-price archive](https://enfy.nl/api) and [Zonneplan's 2026 tariff components](https://www.zonneplan.nl/blog/dit-verandert-er-aan-je-energierekening-in-2026). The import verifies the formula against a complete live EpexPrijzen day, checks timestamps including the autumn clock change, and records the source and actual import time. The daily job follows its usual EpexPrijzen feed. Accuracy and published price views use collected live quotes.

On the Pi, preview an inclusive historical range first. Add `--apply` to save the reconstructed prices for training. Use dates from 1 August through 31 December 2026, ending before today.

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/price_archive.py --start 2026-08-01 --end 2026-11-30
```

Archived prices are available to forecast runs after the import. The validation still needs 14 days of actual delivery prices and uses the archive only on folds issued after its arrival. Saved forecast accuracy and the regional weather test still depend on collected forecasts.

### Regional price inputs

| Input | Open-Meteo sampling points |
| --- | --- |
| Dutch solar irradiance (W/m²) | Zeeland, Flevoland and Groningen |
| Dutch North Sea wind (m/s at 120 m) | Offshore near Borssele and Hollandse Kust Noord |
| Northern German wind (m/s at 120 m) | German Bight, Lower Saxony and Schleswig-Holstein |

Each value is an hourly average across its points. Solar averages line up with the hour they describe. These are weather proxies for generation, and their effect on prices is learned from data. The app stores the snapshots in the new `market_weather` table of the existing SQLite database. Upgrading preserves existing price history and Almere weather.

An existing installation with enough price history needs roughly **three weeks** of regional snapshots before testing the regional model, including at least seven usable training days and all 14 validation days. Until then, the current price model runs as usual. `data/forecast.json` shows whether the trained model includes the new inputs in `regional_weather_in_model`. A regional fetch outage does not block the daily forecast. Missing regional inputs are accepted, and the app tracks regional outages separately.

The winner is refit on all eligible history. A trained model uses three `HistGradientBoostingRegressor(loss="quantile")` models at 0.1/0.5/0.9. If the outputs cross, the bounds are adjusted around the model's median so the center and recursive price lags stay consistent. The baseline's bands are heuristic and a charging window's average bounds are indicative. Use recorded live coverage and error by lead to see how the bands perform. The industry benchmark uses seasonally matched price comparisons and long tests. Our shorter Zonneplan history takes time to accumulate. [Electricity forecasting benchmark](https://doi.org/10.1016/j.apenergy.2021.116983)

### Check the accuracy of the charging forecast

The daily accuracy figure is for the **blind next-day model**. Sunday's message includes a separate section for days **2–7 ahead**. After **14 complete estimated delivery days** per lead, it reports average absolute price error, p10–p90 coverage, and the extra all-in price paid when selecting the forecast's cheapest one-hour window instead of the published cheapest hour. The charging metric assumes equal energy in each quarter and compares one continuous hour within the same day. Published quotes in the forecast and incomplete delivery days are excluded. The blind next-day figure remains separate in the detailed `forecast` reply. The read-only Pi report also includes signed bias and the last-week benchmark:

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/score.py --days 56
```

### Optional external forecast check

The [Stroomvoorspelling.nl Basis API](https://stroomvoorspelling.nl/wiki/?p=forecast) returns up to 48 hours counted from midnight today. Set `STROOMVOORSPELLING_API_KEY` and `STROOMVOORSPELLING_API_SECRET` from **Mijn account → API-key** in the Pi's `.env` and restart the forecasting service. The app attempts one request per Amsterdam day at 11:30 with a catch-up window before noon. This captures tomorrow's estimates before day-ahead publication when available.

The app stores its own forecast at the same time and scores both hourly curves against averages of four published Zonneplan quarters. It skips any hour already published at forecast time. The weekly update reports both errors over the same matched hours. The provider's indicative retail tariff can differ from Zonneplan's. These snapshots are for comparison. The normal 15:30 price feed and model training continue to use Zonneplan history.

The report groups saved estimates by lead day, excludes published prices and scores only complete delivery days in the past. It uses the last available issue on each Amsterdam date. The last-week benchmark repeats the same quarter from the previous week, if it had already been collected. The paired columns compare both models on exactly the same quarters. Compare the number of quarters, MAE, how often the published price landed inside the band, and how wide the band was. About 80% of prices should fall within well-calibrated p10–p90 bands. With few days of data, these figures can change substantially from one day to the next.

### Give feedback

Send `helpful` or `not helpful` on WhatsApp to rate the most recent daily or weekly update. The rating is stored separately from the price data, and the model continues to train on published Zonneplan prices.

Add a 👍 or 👎 reaction to a new daily or weekly message to rate how useful the advice was. The Pi checks total reaction counts on its own recent messages every two hours through the same webhook. Everyone who can react in that channel contributes to the total. The app stores the totals locally and can show recent votes in the weekly message. Forecast training still learns from published Zonneplan prices, so a vote about whether advice fit your schedule cannot alter the price labels. To turn collection off, set `DISCORD_FEEDBACK=0` in `.env` and restart the service.

## Files and maintenance

- `fetch.py`: public prices and weather, retries and validation.
- `train.py` / `model.py`: chronological model selection, shared features, recursive forecasts.
- `predict.py`: seven-day estimates plus `data/forecast.json` for offline inspection.
- `score.py`: complete-day MAE and interval coverage.
- `notify.py`: daily/cheap/weekly formatting and routing to the selected channel.
- `whatsapp_service.py` / `whatsapp.py`: WhatsApp polling, the message queue and delivery.
- `wa_templates.py` / `wa_commands.py`: scheduled templates and on-demand battery and forecast replies.
- `car.py`: battery telemetry, commute energy and charge optimizer.
- `commute_learning.py`: infer commute energy use from Polestar battery readings and calibrate the estimate.
- `main.py`: scheduler, failure tracking, process lock and command-line actions.
- `common.py`: configuration, SQLite schema, timezone and rotating logs.

No `app.py` is needed: v1 deliberately has no web server or open port 5000. Discord delivery is deduplicated locally; like most webhook senders, an accepted message whose HTTP response is lost can be delivered again after retry. Expired alerts are not replayed. Cheap notifications are capped by local date; manual `--car-plan` messages are user-requested updates, separate from automatic alerts.

For backups while the service is running, use SQLite's backup API rather than copying only the `.sqlite3` file (WAL may hold recent transactions). Back up `data/`, `.env` securely and your custom configuration. Never load someone else's pickle model. To update, stop the service, pull Git changes, rerun `bash setup.sh`, then restart the service. The setup script does not delete old files or data.

Offline tests (no Discord message, car login or live network required):

```bash
python -m unittest discover -s tests -v
```

Run locally on Windows if desired:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env, then:
.\.venv\Scripts\python.exe main.py --once
```

Defaults are designed for a personal, non-commercial installation; check Open-Meteo's usage terms if deploying commercially.
