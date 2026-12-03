#!/usr/bin/env bash
set -euo pipefail

# Run on your computer after prepare_new_server.sh:
# bash scripts/migrate_to_new_server.sh USER@NEW_IP
new_host="${1:?Usage: bash scripts/migrate_to_new_server.sh USER@NEW_IP}"
old_host="${OLD_HOST:-mfd-bot}"
if [[ "$new_host" == "$old_host" ]]; then
  echo "Old and new SSH hosts must differ." >&2
  exit 1
fi

old_user="$(ssh "$old_host" id -un)"
old_group="$(ssh "$old_host" id -gn)"
old_home="$(ssh "$old_host" 'printf %s "$HOME"')"
new_user="$(ssh "$new_host" id -un)"
new_group="$(ssh "$new_host" id -gn)"
new_home="$(ssh "$new_host" 'printf %s "$HOME"')"
for path in "$old_home" "$new_home"; do
  if [[ ! "$path" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    echo "Unsupported home directory: $path" >&2
    exit 1
  fi
done

ssh "$old_host" 'test -f "$HOME/media-bot-app/media_bot/app.py"'
ssh "$old_host" 'test -f "$HOME/media-bot-app/secrets.env" && test -d "$HOME/media-bot-data" && test -d "$HOME/media-bot-api-data" && test -d "$HOME/media-bot-api-bin" && test -d "$HOME/media-bot-api-root" && test -f "$HOME/.config/media-bot/tls/privkey.pem"'
ssh "$new_host" 'test -f "$HOME/media-bot-app/media_bot/app.py" && test -x "$HOME/media-bot-venv/bin/python"'
old_arch="$(ssh "$old_host" uname -m)"
new_arch="$(ssh "$new_host" uname -m)"
if [[ "$old_arch" != "$new_arch" ]]; then
  echo "Architecture differs ($old_arch / $new_arch); install Telegram Bot API for the new architecture first." >&2
  exit 1
fi
old_version="$(ssh "$old_host" 'grep -m1 "^SCRIPT_VERSION = " "$HOME/media-bot-app/media_bot/app.py"')"
new_version="$(ssh "$new_host" 'grep -m1 "^SCRIPT_VERSION = " "$HOME/media-bot-app/media_bot/app.py"')"
if [[ "$old_version" != "$new_version" ]]; then
  echo "The GitHub version differs from the running version. Update the repository before migration:" >&2
  echo "old: $old_version; new: $new_version" >&2
  exit 1
fi
source_digest='cd "$HOME/media-bot-app" && { sha256sum main.py; find media_bot -type f -name "*.py" -print0 | sort -z | xargs -0 sha256sum; } | sha256sum | cut -d " " -f 1'
if [[ "$(ssh "$old_host" "$source_digest")" != "$(ssh "$new_host" "$source_digest")" ]]; then
  echo "The application code on GitHub differs from the running bot. Publish the current code before migration." >&2
  exit 1
fi
ssh "$new_host" 'if systemctl is-active --quiet media-bot.service; then echo "New bot is already running" >&2; exit 1; fi'

temporary_dir="$(mktemp -d)"
archive_name="migration-$(date -u +%Y%m%dT%H%M%SZ)-$$.tar.gz"
remote_archive="media-bot-deploy/$archive_name"
old_stopped=0
completed=0
cleanup() {
  rm -rf "$temporary_dir"
  ssh "$new_host" "rm -f \"\$HOME/$remote_archive\"" || true
  if (( old_stopped && ! completed )); then
    echo "Migration failed; attempting to restart the old bot." >&2
    ssh -tt "$new_host" 'sudo systemctl stop media-bot.service telegram-bot-api.service' || true
    ssh -tt "$old_host" 'sudo systemctl start telegram-bot-api.service media-bot.service' || true
  fi
}
trap cleanup EXIT

ssh "$old_host" 'cat /etc/systemd/system/media-bot.service' > "$temporary_dir/media-bot.service"
ssh "$old_host" 'cat /etc/systemd/system/telegram-bot-api.service' > "$temporary_dir/telegram-bot-api.service"
active_env="$(sed -n 's/^EnvironmentFile=//p' "$temporary_dir/media-bot.service" | head -n 1)"
api_env="$(sed -n 's/^EnvironmentFile=//p' "$temporary_dir/telegram-bot-api.service" | head -n 1)"
if [[ "$active_env" != "$api_env" ]]; then
  echo "The two services use different environment files; inspect them before migration." >&2
  exit 1
fi
case "$active_env" in
  "$old_home/media-bot-app/secrets.env") legacy_env=0 ;;
  "$old_home/.config/youtube-bot/secrets.env") legacy_env=1 ;;
  *) echo "Unsupported active EnvironmentFile path: $active_env" >&2; exit 1 ;;
esac
if (( legacy_env )); then
  ssh "$old_host" 'test -f "$HOME/.config/youtube-bot/secrets.env"'
fi
python3 - "$temporary_dir" "$old_home" "$new_home" "$old_user" "$new_user" "$old_group" "$new_group" <<'PY'
from pathlib import Path
import re
import sys

folder, old_home, new_home, old_user, new_user, old_group, new_group = sys.argv[1:]
for name in ("media-bot.service", "telegram-bot-api.service"):
    path = Path(folder) / name
    text = path.read_text()
    text = text.replace(old_home + "/", new_home + "/")
    text = re.sub(r"(?m)^User=" + re.escape(old_user) + r"$", "User=" + new_user, text)
    text = re.sub(r"(?m)^Group=" + re.escape(old_group) + r"$", "Group=" + new_group, text)
    text = re.sub(r"(?m)^EnvironmentFile=.*$", "EnvironmentFile=" + new_home + "/media-bot-app/secrets.env", text)
    path.write_text(text)
PY

echo "Stopping the old bot for a consistent SQLite and media copy..."
old_stopped=1
ssh -tt "$old_host" 'sudo systemctl stop media-bot.service telegram-bot-api.service'

echo "Creating a private migration archive on the new server..."
if (( legacy_env )); then
  ssh "$old_host" 'tar -C "$HOME" -czf - media-bot-app/secrets.env media-bot-data media-bot-api-bin media-bot-api-root media-bot-api-data .config/media-bot/tls .config/youtube-bot/secrets.env' \
    | ssh "$new_host" "umask 077; cat > \"\$HOME/$remote_archive\""
else
  ssh "$old_host" 'tar -C "$HOME" -czf - media-bot-app/secrets.env media-bot-data media-bot-api-bin media-bot-api-root media-bot-api-data .config/media-bot/tls' \
    | ssh "$new_host" "umask 077; cat > \"\$HOME/$remote_archive\""
fi
ssh "$new_host" "test \"\$(stat -c %a \"\$HOME/$remote_archive\")\" = 600 && tar -tzf \"\$HOME/$remote_archive\" >/dev/null"
ssh "$new_host" "tar -C \"\$HOME\" -xzf \"\$HOME/$remote_archive\""
if (( legacy_env )); then
  ssh "$new_host" 'install -m 600 "$HOME/.config/youtube-bot/secrets.env" "$HOME/media-bot-app/secrets.env"'
fi
ssh "$new_host" "python3 - '$old_home' '$new_home'" <<'PY'
from pathlib import Path
import sys

old_home, new_home = sys.argv[1:]
path = Path(new_home) / "media-bot-app/secrets.env"
text = path.read_text()
path.write_text(text.replace(old_home + "/", new_home + "/"))
PY
ssh "$new_host" 'chmod 600 "$HOME/media-bot-app/secrets.env"; test -f "$HOME/media-bot-data/jobs.sqlite3"; test -x "$HOME/media-bot-api-bin/telegram-bot-api"'
scp "$temporary_dir/media-bot.service" "$temporary_dir/telegram-bot-api.service" \
  "$new_host:media-bot-deploy/"
ssh -tt "$new_host" 'sudo install -m 644 "$HOME/media-bot-deploy/media-bot.service" /etc/systemd/system/media-bot.service && sudo install -m 644 "$HOME/media-bot-deploy/telegram-bot-api.service" /etc/systemd/system/telegram-bot-api.service && sudo systemctl daemon-reload && rm -f "$HOME/media-bot-deploy/media-bot.service" "$HOME/media-bot-deploy/telegram-bot-api.service" && mkdir -p "$HOME/media-bot-api-tmp" && chmod 700 "$HOME/media-bot-api-tmp" && chmod 600 "$HOME/media-bot-app/secrets.env" "$HOME/.config/media-bot/tls/privkey.pem" && sudo systemctl enable --now telegram-bot-api.service media-bot.service'
sleep 10
ssh "$new_host" 'systemctl is-active --quiet telegram-bot-api.service && systemctl is-active --quiet media-bot.service'

completed=1
echo "Both services are active on $new_host. The old services remain stopped."
echo "Check a real download and update the public address/DNS from secrets.env if needed."
