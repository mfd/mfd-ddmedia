#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
python3 "$root/bot/scripts/server_layout.py" configure --root "$root"
test -x "$root/telegram-api/bin/telegram-bot-api"
"$root/venv/bin/python" - "$root" <<'PY'
import sys
from pathlib import Path
root=Path(sys.argv[1])
values={}
for line in (root/'secrets.env').read_text().splitlines():
    if '=' in line and not line.lstrip().startswith('#'):
        k,_,v=line.partition('='); values[k]=v.strip().strip('"').strip("'")
for key in ['BOT_TOKEN','OWNER_ID','TELEGRAM_API_ID','TELEGRAM_API_HASH','PUBLIC_BASE_URL','DATA_DIR','TLS_CERT_FILE','TLS_KEY_FILE']:
    if not values.get(key): raise SystemExit('Missing setting: '+key)
for key in ['TLS_CERT_FILE','TLS_KEY_FILE']:
    if not Path(values[key]).is_file(): raise SystemExit('Missing file for '+key)
PY
sudo install -m 644 "$root/deploy/systemd/media-bot.service" /etc/systemd/system/media-bot.service
sudo install -m 644 "$root/deploy/systemd/telegram-bot-api.service" /etc/systemd/system/telegram-bot-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-bot-api.service media-bot.service
sleep 10
systemctl is-active --quiet telegram-bot-api.service
systemctl is-active --quiet media-bot.service
for service in media-bot.service telegram-bot-api.service; do
  pid="$(systemctl show "$service" -p MainPID --value)"
  sleep 3
  test "$pid" -gt 1
  test "$pid" = "$(systemctl show "$service" -p MainPID --value)"
done
systemctl show media-bot.service telegram-bot-api.service -p ActiveState -p MainPID
