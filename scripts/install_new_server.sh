#!/usr/bin/env bash
set -euo pipefail

# Run through prepare_new_server.sh so sudo can prompt over SSH.
if [[ "$(id -u)" -eq 0 ]]; then
  echo "Run this script as a regular SSH user with sudo access, not root." >&2
  exit 1
fi
. /etc/os-release
if [[ "$ID" != ubuntu || "$VERSION_ID" != 24.04 ]]; then
  echo "This script is for Ubuntu 24.04; check packages for $PRETTY_NAME." >&2
  exit 1
fi

app="$HOME/media-bot-app"
venv="$HOME/media-bot-venv"
if [[ -e "$app" || -e "$venv" ]]; then
  echo "The application or virtual environment already exists; refusing to overwrite it." >&2
  exit 1
fi

sudo apt-get update
sudo apt-get install -y git python3 python3-venv ffmpeg ca-certificates
git clone https://github.com/mfd/mfd-ddmedia.git "$app"
test -f "$app/main.py"
python3 -m venv "$venv"
"$venv/bin/python" -m pip install -r "$app/requirements.txt"
mkdir -p "$HOME/media-bot-data" "$HOME/media-bot-api-tmp" \
  "$HOME/media-bot-deploy"
chmod 700 "$HOME/media-bot-data" "$HOME/media-bot-api-tmp" \
  "$HOME/media-bot-deploy"

echo "Code: $app"
echo "Python: $("$venv/bin/python" --version)"
echo "FFmpeg: $(ffmpeg -version | sed -n '1p')"
echo "Next: run scripts/migrate_to_new_server.sh from your Mac."
