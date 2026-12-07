#!/usr/bin/env bash
# Destructive cleanup, only after both services use the new root and real downloads work.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
for service in media-bot.service telegram-bot-api.service; do
  systemctl is-active --quiet "$service"
  systemctl show "$service" -p WorkingDirectory --value | grep -Fq "$root/"
done
test -f "$root/data/jobs.sqlite3"
test -f "$root/secrets.env"
# Keep a single credentials file; old systemd paths are no longer in use.
rm -f "$HOME/.config/youtube-bot/secrets.env"
rm -rf "$HOME/media-bot-app" "$HOME/media-bot-venv" "$root/deploy/relocation-backup"
if test -x "$root/modal-venv/bin/modal"; then
  mkdir -p "$HOME/.local/bin"
  cat > "$HOME/.local/bin/modal" <<EOF
#!/usr/bin/env bash
exec bash "$root/bot/scripts/modal_cli.sh" "\$@"
EOF
  chmod 700 "$HOME/.local/bin/modal"
  rm -rf "$HOME/.venvs/modal"
  rmdir "$HOME/.venvs" 2>/dev/null || true
fi
echo 'Legacy app/venv/env references and relocation backup removed.'
