#!/usr/bin/env bash
set -euo pipefail
version="${1:?Version required}"
[[ "$version" =~ ^[0-9.]+$ ]] || exit 1
root="$(cd "$(dirname "$0")/.." && pwd)"
archive="$root/deploy/release-$version.tar.gz"
stage="$(mktemp -d "$root/deploy/stage-XXXXXX")"
backup="$root/deploy/previous-bot"
maintenance="$root/data/maintenance"
created=0
swapped=0
complete=0
notice_sent=0
notify_owner() {
  BOT_ENV_FILE="$root/secrets.env" "$root/venv/bin/python" "$root/bot/notify.py" "$@"
}
cleanup() {
  if (( swapped && ! complete )); then
    sudo systemctl stop media-bot.service || true
    rm -rf "$root/bot"
    mv "$backup" "$root/bot"
    sudo systemctl start media-bot.service || true
  fi
  (( created == 0 )) || rm -f "$maintenance"
  if (( notice_sent && ! complete )); then
    notify_owner '⚠️ Обновление не завершено. Проверьте состояние бота и журнал сервера.' || true
  fi
  rm -rf "$stage"
  rm -f "$archive" "$root/deploy/deploy-release.sh"
}
trap cleanup EXIT
test -f "$root/secrets.env"
test ! -e "$backup"
tar -xzf "$archive" -C "$stage"
"$root/venv/bin/pip" install -q -r "$stage/bot/requirements.txt"
(cd "$stage/bot" && BOT_TOKEN=123:TEST OWNER_ID=1 DATA_DIR="$stage/test-data" "$root/venv/bin/python" -m unittest discover -s tests -q)
grep -Fq "SCRIPT_VERSION = \"$version\"" "$stage/bot/media_bot/app.py"
sudo -v
test ! -e "$maintenance"
touch "$maintenance"; created=1
"$root/venv/bin/python" - "$root/data/jobs.sqlite3" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as db:
    if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','downloading','processing','uploading')").fetchone()[0]:
        raise SystemExit('Active jobs exist; wait before deployment')
PY
notify_owner '🔧 В боте ведутся технические работы. Скачивание временно приостановлено; сообщу, когда бот снова заработает.'
notice_sent=1
sudo systemctl stop media-bot.service
mv "$root/bot" "$backup"
swapped=1
mv "$stage/bot" "$root/bot"
for name in services specs; do
  mkdir -p "$root/$name"
  cp -a "$stage/$name/." "$root/$name/"
done
cp "$stage/config.example.env" "$stage/README.md" "$stage/.gitignore" "$root/"
sudo systemctl start media-bot.service
pid="$(systemctl show media-bot.service -p MainPID --value)"
sleep 10
systemctl is-active --quiet media-bot.service
test "$pid" -gt 1
test "$pid" = "$(systemctl show media-bot.service -p MainPID --value)"
# A successful deploy must not accumulate old archives/backups.
complete=1
rm -f "$maintenance"
notify_owner --show-changes '✅ Технические работы завершены. Бот снова принимает ссылки.' || true
rm -rf "$backup"
echo "Deployed $version"
