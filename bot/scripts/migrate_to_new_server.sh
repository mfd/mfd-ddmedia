#!/usr/bin/env bash
set -euo pipefail
new_host="${1:?Usage: bash bot/scripts/migrate_to_new_server.sh USER@NEW_IP}"
old_host="${OLD_HOST:-mfd-bot}"
[[ "$new_host" != "$old_host" ]] || { echo 'Hosts must differ' >&2; exit 1; }
new_root="$(ssh "$new_host" 'printf %s "$HOME/mfd-ddmedia"')"
old_root="$(ssh "$old_host" 'printf %s "$HOME/mfd-ddmedia"')"
[[ "$new_root" =~ ^/[A-Za-z0-9._/-]+$ && "$old_root" =~ ^/[A-Za-z0-9._/-]+$ ]] || exit 1
local_root="$(cd "$(dirname "$0")/../.." && pwd)"
# Helpers must be available on the old host even before its layout is converted.
# ROOT for the exported manifest must refer to the real project, not helpers/.
ssh "$old_host" "mkdir -p '$old_root/bot/scripts'"
scp "$local_root/bot/scripts/server_layout.py" "$local_root/bot/scripts/migration_archive.py" "$old_host:$old_root/bot/scripts/"
ssh "$new_host" "test -x '$new_root/venv/bin/python'; test -f '$new_root/bot/main.py'; ! systemctl is-active --quiet media-bot.service"
[[ "$(ssh "$old_host" uname -m)" == "$(ssh "$new_host" uname -m)" ]] || { echo 'Architecture differs; install matching Telegram API manually.' >&2; exit 1; }
old_code="$(ssh "$old_host" 'if test -f "$HOME/mfd-ddmedia/data/jobs.sqlite3"; then printf %s "$HOME/mfd-ddmedia/bot"; else printf %s "$HOME/media-bot-app"; fi')"
checksum='find media_bot -type f -name "*.py" -print0 | sort -z | xargs -0 sha256sum; sha256sum main.py'
[[ "$(ssh "$old_host" "cd '$old_code'; { $checksum; } | sha256sum")" == "$(ssh "$new_host" "cd '$new_root/bot'; { $checksum; } | sha256sum")" ]] || { echo 'Publish the current bot code to GitHub before migration.' >&2; exit 1; }
archive="$new_root/deploy/migration-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
stopped=0
completed=0
cleanup() {
  if (( stopped && ! completed )); then
    # Restart old only after the new services are confirmed stopped.
    if ssh -tt "$new_host" 'sudo systemctl stop media-bot.service telegram-bot-api.service'; then
      ssh -tt "$old_host" 'sudo systemctl start telegram-bot-api.service media-bot.service' || true
    else echo 'Could not stop destination; old services left stopped to avoid two pollers.' >&2; fi
  fi
  ssh "$new_host" "rm -f '$archive'" || true
}
trap cleanup EXIT
ssh -tt "$old_host" 'sudo systemctl stop media-bot.service telegram-bot-api.service'
stopped=1
ssh "$old_host" "python3 '$old_root/bot/scripts/migration_archive.py' export" | ssh "$new_host" "umask 077; cat > '$archive'"
ssh "$new_host" "tar -tzf '$archive' >/dev/null; python3 '$new_root/bot/scripts/migration_archive.py' import '$archive'"
ssh -tt "$new_host" "bash '$new_root/bot/scripts/activate_services.sh'"
completed=1
echo 'Migration complete. Old bot remains stopped. Check Telegram and update DNS from secrets.env.'
