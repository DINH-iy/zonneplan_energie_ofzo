# Connect the advisor to WhatsApp

The Pi uses Twilio’s WhatsApp Business sender. It checks for incoming messages over HTTPS from the configured phone every 30 seconds. Set the sender’s incoming webhook to empty and disable any standard auto reply. Prices and forecasts stay in the existing SQLite database. [Twilio sender configuration](https://help.twilio.com/articles/55716185417627) · [Messages API](https://www.twilio.com/docs/messaging/api/message-resource)

1. Register a **production WhatsApp sender** in Twilio. You'll need a Twilio account and a WhatsApp Business sender number to message from your personal WhatsApp. Twilio bills for messages, and Meta's messaging fees can also apply. [Register a sender](https://www.twilio.com/docs/whatsapp/self-sign-up) · [Pricing](https://www.twilio.com/en-us/whatsapp/pricing)
2. In Twilio, create a **Standard API key** and save its SID and secret. The account SID begins with `AC` and the API key SID begins with `SK`. [Twilio API keys](https://www.twilio.com/docs/iam/api-keys)
3. Use **Content Template Builder** to create the daily, weekly, cheap-window and fetch-alert templates. Select **Text** and submit each for WhatsApp approval as a utility message. Copy the body and sample values exactly from the command below. After approval, copy each template’s `HX` Content SID. The app uses templates for scheduled messages, including when you haven't sent a message in the last 24 hours. [Template approval guide](https://www.twilio.com/docs/whatsapp/tutorial/send-whatsapp-notification-messages-templates)

```bash
/opt/electricity-forecast/.venv/bin/python /opt/electricity-forecast/whatsapp_service.py --templates
```

Edit `sudo nano /opt/electricity-forecast/.env` on the Pi. Keep your Polestar settings. Replace the values below with your own, using international phone numbers such as `+316…` with the full number and no spaces.

```dotenv
NOTIFICATION_CHANNEL=whatsapp
TWILIO_ACCOUNT_SID=
TWILIO_API_KEY_SID=
TWILIO_API_KEY_SECRET=
WHATSAPP_FROM=
WHATSAPP_TO=
WHATSAPP_DAILY_CONTENT_SID=
WHATSAPP_WEEKLY_CONTENT_SID=
WHATSAPP_CHEAP_CONTENT_SID=
WHATSAPP_ALERT_CONTENT_SID=
```

`WHATSAPP_FROM` is the Twilio sender number. `WHATSAPP_TO` is your own WhatsApp number. The advisor accepts commands only from that number.

```bash
sudo -u electricity-forecast /opt/electricity-forecast/.venv/bin/python \
  /opt/electricity-forecast/whatsapp_service.py --check-config
sudo systemctl enable --now electricity-forecast.service
sudo systemctl restart electricity-forecast.service
sudo systemctl enable --now electricity-whatsapp.service
```

The configuration check authenticates to Twilio and checks the four IDs are present. Verify that each template shows **Approved** in Twilio. Then, from your own WhatsApp, text **`start`** to the sender to enable the daily 15:30 and Sunday 18:00 updates and alerts. Text **`charge`** to verify the whole connection. The next normal poll is within about 30 seconds, plus time to read your car.

| Send | Result |
| --- | --- |
| `charge` or `status` | Battery percentage, reading time and charging plan from the latest saved prices |
| `charge 42` | Plan using the percentage you enter, useful when the car has an old reading |
| `forecast` | Seven-day outlook and accuracy by lead day when enough days can be scored |
| `helpful` or `not helpful` | Rate the latest scheduled forecast |
| `start` or `stop` | Enable or pause scheduled messages |
| `help` | Command list |

Check delivery problems with `sudo journalctl -u electricity-whatsapp -n 40 --no-pager` or look up the message status in Twilio. A log saying Twilio **accepted** a message means Twilio queued it. Delivery is confirmed separately by WhatsApp and shown in Twilio’s message log. To pause all messaging while keeping the forecast and price collection running, set `NOTIFICATION_CHANNEL=off`, stop `electricity-whatsapp`, and restart `electricity-forecast`.
