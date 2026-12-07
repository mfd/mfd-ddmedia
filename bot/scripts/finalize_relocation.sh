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
# TLS was copied because its old parent may be root-owned. Check byte-for-byte
# equality before removing the old key/certificate copy.
if test -d "$HOME/.config/media-bot/tls"; then
  for file in "$HOME/.config/media-bot/tls/"*; do
    test -f "$file" || continue
    cmp -s "$file" "$root/config/tls/$(basename "$file")"
  done
  for file in "$HOME/.config/media-bot/tls/"*; do
    test -f "$file" || continue
    rm -f "$file"
  done
  # An empty directory under a root-owned parent can remain; it holds no keys.
  rmdir "$HOME/.config/media-bot/tls" 2>/dev/null || true
fi
# Keep a single credentials file; old systemd paths are no longer in use.
rm -f "$HOME/.config/youtube-bot/secrets.env"
rm -rf "$HOME/media-bot-app" "$HOME/media-bot-venv" "$root/deploy/relocation-backup"
if test -x "$root/services/modal/venv/bin/modal"; then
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
