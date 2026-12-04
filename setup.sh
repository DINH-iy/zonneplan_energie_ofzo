#!/usr/bin/env bash
# Run from this repository on a 64-bit Raspberry Pi OS / Debian machine.
set -euo pipefail
if [[ ${EUID} -eq 0 ]]; then
  echo 'Run as your normal Pi user; the script requests sudo where needed.'
  exit 1
fi
SOURCE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
TARGET=/opt/electricity-forecast
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-dev git rsync libgomp1
python3 -c 'import sys; assert sys.version_info >= (3,10), "Python 3.10+ required"'
if ! id electricity-forecast >/dev/null 2>&1; then
  sudo useradd --system --home-dir "$TARGET" --shell /usr/sbin/nologin electricity-forecast
fi
sudo mkdir -p "$TARGET/data" "$TARGET/logs"
if [[ "$SOURCE" != "$TARGET" ]]; then
  # Never overwrite secrets, live SQLite files, models or existing logs.
  sudo rsync -a --exclude=.git --exclude=.venv --exclude=.env --exclude=data --exclude=logs \
    --exclude=__pycache__ --exclude=.runtime --exclude=/android/ --exclude=/secrets/ \
    --exclude=firebase-service-account.json --exclude=google-services.json "$SOURCE/" "$TARGET/"
fi
sudo python3 -m venv "$TARGET/.venv"
sudo "$TARGET/.venv/bin/python" -m pip install -r "$TARGET/requirements.txt"
if [[ ! -f "$TARGET/.env" ]]; then
  sudo cp "$TARGET/.env.example" "$TARGET/.env"
fi
sudo chown root:electricity-forecast "$TARGET/.env"
sudo chmod 640 "$TARGET/.env"
sudo chown -R electricity-forecast:electricity-forecast "$TARGET/data" "$TARGET/logs"
sudo install -m 644 "$TARGET/electricity-forecast.service" /etc/systemd/system/electricity-forecast.service
sudo install -m 644 "$TARGET/electricity-whatsapp.service" /etc/systemd/system/electricity-whatsapp.service
sudo install -m 644 "$TARGET/electricity-phone-api.service" /etc/systemd/system/electricity-phone-api.service
sudo install -m 644 "$TARGET/electricity-phone-push.service" /etc/systemd/system/electricity-phone-push.service
sudo systemctl daemon-reload
echo 'Installed. Set up your notification channel in /opt/electricity-forecast/.env.'
echo 'Then test and start using the commands in README.md.'
