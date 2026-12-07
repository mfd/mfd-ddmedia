#!/usr/bin/env bash
set -euo pipefail
[[ $(id -u) != 0 ]] || { echo 'Run as a regular user with sudo access.' >&2; exit 1; }
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || { echo 'Ubuntu 24.04 required.' >&2; exit 1; }
root="${MFD_ROOT:-$HOME/mfd-ddmedia}"
[[ ! -e "$root" ]] || { echo "Already exists: $root" >&2; exit 1; }
sudo apt-get update
sudo apt-get install -y git python3 python3-venv ffmpeg ca-certificates openssl musl
git clone https://github.com/mfd/mfd-ddmedia.git "$root"
python3 -m venv "$root/venv"
"$root/venv/bin/pip" install -r "$root/bot/requirements.txt"
python3 -m venv "$root/services/modal/venv"
"$root/services/modal/venv/bin/pip" install modal "fastapi[standard]" python-multipart python-dotenv
python3 "$root/bot/scripts/server_layout.py" configure --root "$root"
echo "Installed code and dependencies in $root. Fill $root/secrets.env."
echo 'For a new bot: install Telegram Bot API, configure TLS, then run bot/scripts/activate_services.sh.'
echo 'For migration: run migrate_to_new_server.sh from your computer.'
